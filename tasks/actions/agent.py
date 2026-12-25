"""actions 待办任务非流式提取 Agent：
调用 LLMClient 提取标准 7 字段待办；
支持纯数据驱动的待办双态执行逻辑（传 time 走 Calendar，未传 time 跳过 Calendar）；
用户级目录物理隔离落盘至 data/{user_id}/output/{request_id}/actions.json。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from infra.calendar import enrich_actions_deadlines
from infra.calendar.llm import CalendarLLM
from infra.calendar.tool import normalize_meeting_start
from infra.llm.client import LLMClient
from tasks.actions.coverage import CoverageResult, check_user_coverage
from tasks.actions.dedupe import merge_user_ai_async
from tasks.actions.prompts import AI_ACTIONS_SYSTEM_PROMPT, USER_ACTIONS_SYSTEM_PROMPT

logger = logging.getLogger(__name__)

DEFAULT_DATA_DIR = Path(__file__).resolve().parents[2] / "data"

STANDARD_ACTION_FIELDS = (
    "title",
    "item",
    "owner",
    "deadline",
    "collaborators",
    "acceptance_criteria",
    "dependency",
    "origin",
)


def _format_aux_item(data: Any) -> str:
    """归一化辅助输入为文本。"""
    if not data:
        return ""
    if isinstance(data, str):
        return data.strip()
    if isinstance(data, list):
        return "\n".join(f"- {item}" if isinstance(item, str) else str(item) for item in data)
    return str(data).strip()


_ALLOWED_TEXT_KEYS = {"transcript", "actions_text", "keypoints", "notes", "vision_info"}

FULL_CONTEXT_MAX_CHARS = 5000
LOCAL_CONTEXT_MAX_CHARS = 5000
PRE_CONTEXT_CHARS = 600
POST_CONTEXT_CHARS = 300
CONTEXT_LOCATE_THRESHOLD = 0.45

_LOCATE_PUNCT_RE = re.compile(r"[\s，。；：、！？,.;:!?（）()\[\]【】《》\"'“”‘’\-—_/\\|]+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?])")


def _norm_for_locate(text: str) -> str:
    return _LOCATE_PUNCT_RE.sub("", text).lower()


def _split_transcript_sentences(transcript: str) -> list[str]:
    """按换行与句末标点切分会议原文，保持原始顺序。"""
    sentences: list[str] = []
    for raw_line in transcript.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if len(line) <= 200:
            sentences.append(line)
        else:
            for part in _SENTENCE_SPLIT_RE.split(line):
                p = part.strip()
                if p:
                    sentences.append(p)
    return sentences


def _locate_anchor_indices(
    sentences: list[str], actions_text: list[str]
) -> list[int]:
    """为每条用户标记定位最匹配的原文句索引。"""
    norm_sentences = [_norm_for_locate(s) for s in sentences]
    hits: list[int] = []
    for query in actions_text:
        norm_q = _norm_for_locate(query)
        if not norm_q:
            continue

        matched_idx: int | None = None
        if len(norm_q) >= 4:
            for idx, norm_s in enumerate(norm_sentences):
                if not norm_s:
                    continue
                if norm_q in norm_s or (len(norm_s) >= 4 and norm_s in norm_q):
                    matched_idx = idx
                    break

        if matched_idx is None:
            best_score = 0.0
            best_idx: int | None = None
            for idx, norm_s in enumerate(norm_sentences):
                if not norm_s:
                    continue
                score = SequenceMatcher(None, norm_q, norm_s).ratio()
                if score > best_score:
                    best_score = score
                    best_idx = idx
            if best_idx is not None and best_score >= CONTEXT_LOCATE_THRESHOLD:
                matched_idx = best_idx

        if matched_idx is not None:
            hits.append(matched_idx)
    return hits


def _slice_windows_by_budget(
    sentences: list[str],
    hits: list[int],
    pre_chars: int,
    post_chars: int,
) -> str:
    """按字符预算沿完整句边界扩窗并合并重叠区间。"""
    intervals: list[tuple[int, int]] = []
    n = len(sentences)
    for idx in hits:
        left = idx
        acc_pre = 0
        while left > 0 and acc_pre < pre_chars:
            left -= 1
            acc_pre += len(sentences[left]) + 1

        right = idx
        acc_post = 0
        while right < n - 1 and acc_post < post_chars:
            right += 1
            acc_post += len(sentences[right]) + 1

        intervals.append((left, right))

    intervals.sort()
    merged: list[list[int]] = []
    for start, end in intervals:
        if not merged or start > merged[-1][1] + 1:
            merged.append([start, end])
        else:
            merged[-1][1] = max(merged[-1][1], end)

    chunks = ["\n".join(sentences[s : e + 1]) for s, e in merged]
    return "\n...\n".join(chunks)


def _build_user_context(transcript: str, actions_text: list[str]) -> str:
    """为用户通道构建自适应原文上下文（5000字直通，超出按字符预算切片）。"""
    text = (transcript or "").strip()
    if not text:
        return ""
    if len(text) <= FULL_CONTEXT_MAX_CHARS:
        return text

    sentences = _split_transcript_sentences(text)
    if not sentences:
        return text[:LOCAL_CONTEXT_MAX_CHARS]

    hits = _locate_anchor_indices(sentences, actions_text)
    if not hits:
        return f"{text[:2000].rstrip()}\n...\n{text[-2000:].lstrip()}"

    context = _slice_windows_by_budget(
        sentences, hits, PRE_CONTEXT_CHARS, POST_CONTEXT_CHARS
    )
    if len(context) > LOCAL_CONTEXT_MAX_CHARS:
        context = _slice_windows_by_budget(
            sentences, hits, PRE_CONTEXT_CHARS // 2, POST_CONTEXT_CHARS // 2
        )
    if len(context) > LOCAL_CONTEXT_MAX_CHARS:
        context = context[:LOCAL_CONTEXT_MAX_CHARS].rstrip()
    return context


def _validate_texts_keys(texts: dict[str, Any] | None) -> dict[str, Any]:
    """校验 texts 仅包含受支持的 key。"""
    if not texts:
        return {}
    if not isinstance(texts, dict):
        raise ValueError("texts 必须是字典")
    unknown = set(texts.keys()) - _ALLOWED_TEXT_KEYS
    if unknown:
        raise ValueError(
            f"texts 仅支持 {sorted(_ALLOWED_TEXT_KEYS)}，禁止使用废弃别名: {sorted(unknown)}"
        )
    return texts


def build_ai_actions_message(transcript: str, texts: dict[str, Any] | None = None) -> str:
    """原文通道 User Message：transcript + keypoints/notes/vision，排除 actions_text。"""
    data = _validate_texts_keys(texts)
    parts: list[str] = [f"【会议原文】\n{transcript.strip()}"]
    if kp := _format_aux_item(data.get("keypoints")):
        parts.append(f"【用户核心关键点】\n{kp}")
    if notes := _format_aux_item(data.get("notes")):
        parts.append(f"【用户划线原话与笔记】\n{notes}")
    if vision := _format_aux_item(data.get("vision_info")):
        parts.append(f"【视觉信息参考(OCR)】\n{vision}")
    return "\n\n".join(parts)


def build_user_actions_message(
    actions_text: list[str], transcript: str = ""
) -> str:
    """用户通道 User Message：actions_text 数组 + 自适应原文参考。"""
    if not isinstance(actions_text, list) or not all(
        isinstance(x, str) and x.strip() for x in actions_text
    ):
        raise ValueError("actions_text 必须是非空字符串组成的数组")
    payload = [x.strip() for x in actions_text]
    parts = ["【用户标记待办原文】\n" + json.dumps(payload, ensure_ascii=False)]
    if context := _build_user_context(transcript, payload):
        parts.append(f"【会议原文参考】\n{context}")
    return "\n\n".join(parts)


def _parse_actions_response(res: Any) -> list[dict[str, Any]]:
    """解析 LLM 返回的 actions 数组；非法结构抛错以触发重试。"""
    if isinstance(res, dict):
        actions = res.get("actions")
        if actions is None:
            return []
        if not isinstance(actions, list):
            raise ValueError("LLM 返回的 actions 必须是数组")
        return [item for item in actions if isinstance(item, dict)]
    if isinstance(res, list):
        return [item for item in res if isinstance(item, dict)]
    raise ValueError(f"LLM 返回类型非法：{type(res)}")


async def _chat_actions_with_retry(
    client: LLMClient,
    system_prompt: str,
    user_message: str,
    channel: str,
) -> list[dict[str, Any]]:
    """单通道调用：失败或解析失败时重试一次。"""
    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            res = await client.chat_json(
                system_prompt=system_prompt,
                user_prompt=user_message,
                temperature=0.0,
                max_tokens=4096,
            )
            return _parse_actions_response(res)
        except Exception as exc:
            last_exc = exc
            logger.warning(
                "[ACTIONS:LLM:RETRY] channel=%s attempt=%d err=%s",
                channel,
                attempt + 1,
                exc,
            )
    assert last_exc is not None
    raise last_exc


def normalize_action_item(
    raw: dict[str, Any], origin: str = "ai"
) -> dict[str, Any] | None:
    """标准化单个待办字段。

    - origin="ai"：保持严格准入，owner 必须非空；
    - origin="user"：放宽 owner 必填，至少保留 title/item。
    """
    if not isinstance(raw, dict):
        return None

    origin_val = str(origin or "ai").strip().lower()
    if origin_val not in ("user", "ai"):
        raise ValueError(f"origin 仅支持 'user' 或 'ai'，收到：{origin!r}")

    item_text = str(raw.get("item") or "").strip()
    title = str(raw.get("title") or "").strip()

    if origin_val == "user":
        if not item_text and title:
            item_text = title
        if not title and item_text:
            title = item_text[:12]
    elif not title and item_text:
        title = item_text[:12]

    owner = raw.get("owner")
    owner_str = str(owner).strip() if owner is not None else ""
    owner_missing = (not owner_str) or owner_str.lower() in (
        "null",
        "none",
        "未指定",
        "待定",
    )

    # 准入门槛
    if not item_text:
        return None
    if origin_val == "ai" and owner_missing:
        return None

    deadline = raw.get("deadline")
    deadline_val = (
        str(deadline).strip()
        if deadline is not None
        and str(deadline).strip().lower() not in ("null", "none")
        else None
    )

    collabs = raw.get("collaborators")
    if isinstance(collabs, list):
        collaborators = [str(c).strip() for c in collabs if str(c).strip()]
    elif isinstance(collabs, str) and collabs.strip():
        collaborators = [collabs.strip()]
    else:
        collaborators = []

    acc = raw.get("acceptance_criteria")
    acceptance_criteria = (
        str(acc).strip()
        if acc is not None and str(acc).strip().lower() not in ("null", "none")
        else None
    )

    dep = raw.get("dependency")
    dependency = (
        str(dep).strip()
        if dep is not None and str(dep).strip().lower() not in ("null", "none")
        else None
    )

    return {
        "title": title,
        "item": item_text,
        "owner": None if owner_missing else owner_str,
        "deadline": deadline_val,
        "collaborators": collaborators,
        "acceptance_criteria": acceptance_criteria,
        "dependency": dependency,
        "origin": origin_val,
    }


def _fallback_user_actions(actions_text: list[str]) -> list[dict[str, Any]]:
    """用户通道失败时，按输入逐条生成最小兜底待办。"""
    fallback: list[dict[str, Any]] = []
    for text in actions_text:
        norm = normalize_action_item(
            {
                "title": text[:12],
                "item": text,
                "owner": None,
                "deadline": None,
                "collaborators": [],
                "acceptance_criteria": None,
                "dependency": None,
            },
            origin="user",
        )
        if norm is not None:
            fallback.append(norm)
    return fallback


async def extract_actions_agent(
    *,
    transcript: str,
    meeting_start_time: str = "",
    texts: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
    user_id: str = "default",
    request_id: str = "",
    output_path: Path | str | None = None,
    llm_client: LLMClient | None = None,
) -> dict[str, Any]:
    """执行待办事项提取，支持基于会议时间的双态执行与用户级目录隔离落盘。

    双态逻辑：
    - 态 A：提供了有效会议时间 (meeting_start_time 或 extra.time 非空)
      -> 必须执行 Calendar 推导，产出并保存 {"actions": [...], "actions_update": [...]}
    - 态 B：未提供会议时间 (为空或未传)
      -> 完全跳过 Calendar (0ms 开销，0 次多余模型调用)，产出并保存 {"actions": [...]}

    Args:
        transcript: 会议原文文本
        meeting_start_time: 会议开始时间（非空触发态 A，空则触发态 B）；仅接受
            ``YYYY-MM-DD HH:MM:SS`` 或 ``YYYY-MM-DD HH:MM``，非法格式抛 MeetingTimeFormatError
        texts: 辅助参考文本字典（actions_text, keypoints, notes, vision）
        extra: 扩展字段字典（可含 time 等）
        user_id: 用户唯一标识，用于目录物理隔离（默认 "default"）
        request_id: 请求跟踪 ID（若为空则自动通过 uuid.uuid4().hex 生成）
        output_path: 输出落盘路径（默认 data/{user_id}/output/{request_id}/actions.json）
        llm_client: 可选的大模型客户端实例

    Returns:
        包含 actions（及 actions_update，若有）、code、message、monitor 等标准字段的响应字典
    """
    if not isinstance(transcript, str) or not transcript.strip():
        raise ValueError("transcript 不能为空")

    start_time = time.perf_counter()
    req_id = request_id or uuid.uuid4().hex
    uid = user_id or "default"
    client = llm_client or LLMClient()
    extra_params = extra or {}

    actions_text: list[str] = []
    if texts and "actions_text" in texts:
        raw_actions_text = texts["actions_text"]
        if not isinstance(raw_actions_text, list) or not all(
            isinstance(x, str) and x.strip() for x in raw_actions_text
        ):
            raise ValueError("actions_text 必须是非空字符串组成的数组")
        actions_text = [x.strip() for x in raw_actions_text]

    # 1. 判定双态触发条件：是否提供了有效会议起始时间
    raw_start_time = (
        meeting_start_time.strip()
        if meeting_start_time and meeting_start_time.strip()
        else str(extra_params.get("time") or "").strip()
    )
    # 严格校验并归一化为 YYYY-MM-DDTHH:MM:SS+08:00；非法格式直接抛错，不再静默降级
    start_time_val = normalize_meeting_start(raw_start_time)
    has_time = bool(start_time_val)

    # 2. 组装两个通道的输入与 Prompt
    ai_message = build_ai_actions_message(transcript=transcript, texts=texts)
    user_message = (
        build_user_actions_message(actions_text, transcript=transcript)
        if actions_text
        else ""
    )

    # 3. 双通道并行抽取；任一通道失败不影响另一通道
    async def _run_ai() -> list[dict[str, Any]]:
        return await _chat_actions_with_retry(
            client, AI_ACTIONS_SYSTEM_PROMPT, ai_message, "ai"
        )

    async def _run_user() -> list[dict[str, Any]]:
        return await _chat_actions_with_retry(
            client, USER_ACTIONS_SYSTEM_PROMPT, user_message, "user"
        )

    if actions_text:
        ai_result, user_result = await asyncio.gather(
            _run_ai(), _run_user(), return_exceptions=True
        )
    else:
        ai_result = (await asyncio.gather(_run_ai(), return_exceptions=True))[0]
        user_result = []

    user_fallback_count = 0
    if isinstance(ai_result, Exception):
        logger.error("[ACTIONS:AI:ERROR] %s", ai_result)
        ai_raw: list[dict[str, Any]] = []
    else:
        ai_raw = ai_result

    if actions_text:
        if isinstance(user_result, Exception):
            logger.error("[ACTIONS:USER:ERROR] %s", user_result)
            user_actions = _fallback_user_actions(actions_text)
            user_fallback_count = len(user_actions)
        else:
            user_actions = [
                norm
                for item in user_result
                if (norm := normalize_action_item(item, origin="user")) is not None
            ]
    else:
        user_actions = []

    ai_actions = [
        norm
        for item in ai_raw
        if (norm := normalize_action_item(item, origin="ai")) is not None
    ]

    # 4. 用户通道覆盖校验（只审计，不修复）
    if actions_text:
        coverage = check_user_coverage(actions_text, user_actions)
        logger.info(
            "[ACTIONS:USER:COVERAGE] covered=%s dropped=%s",
            coverage.covered,
            coverage.dropped,
        )
        for idx in coverage.dropped:
            logger.info(
                "[ACTIONS:USER:DROPPED] index=%d text=%r", idx, actions_text[idx]
            )
    else:
        coverage = CoverageResult()

    # 5. 用户 vs AI 语义去重（Stage 1 精确 -> 轻量 LLM 下标配对 -> 异常降级规则模糊）
    try:
        merged_actions = await merge_user_ai_async(
            user_actions, ai_actions, llm_client=client
        )
    except Exception as dedupe_err:
        logger.warning("[ACTIONS:DEDUPE:FALLBACK] %s", dedupe_err, exc_info=True)
        merged_actions = [dict(action, origin="user") for action in user_actions]
        merged_actions.extend(dict(action, origin="ai") for action in ai_actions)

    # 6. 双态分支执行
    enriched_actions: list[dict[str, Any]] | None = None

    if has_time:
        # 态 A：提供了时间，必须执行 Calendar 绝对时间推导
        try:
            cal_client = CalendarLLM(client)
            enriched_actions = await enrich_actions_deadlines(
                actions=merged_actions,
                meeting_start_time=start_time_val,
                client=cal_client,
                use_fast_path=True,
            )
        except Exception as cal_err:
            logger.warning(f"[ActionsAgent] Calendar 回填异常: {cal_err}", exc_info=True)
            # 兜底降级
            enriched_actions = []
            for act in merged_actions:
                item_copy = dict(act)
                item_copy["deadline_raw"] = act.get("deadline")
                item_copy["deadline_display"] = act.get("deadline")
                item_copy["deadline"] = None
                enriched_actions.append(item_copy)
    else:
        # 态 B：未传时间，完全跳过 Calendar（0ms 开销）
        logger.info("[ACTIONS:STATE] mode=without_time skip_calendar=true")

    target_actions = enriched_actions if (has_time and enriched_actions is not None) else merged_actions
    target_file_name = "actions_update.json" if (has_time and enriched_actions is not None) else "actions.json"

    # 7. 用户级隔离落盘（纯平铺 JSON 数组）
    if output_path:
        target_path = Path(output_path)
        target_dir = target_path.parent
    else:
        target_dir = DEFAULT_DATA_DIR / uid / "output" / req_id
        target_path = target_dir / target_file_name

    target_dir.mkdir(parents=True, exist_ok=True)
    actions_file = target_dir / "actions.json"
    try:
        actions_file.write_text(
            json.dumps(merged_actions, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        logger.info(f"[ARTIFACT:SAVE] type=actions path={actions_file}")
    except Exception as io_err:
        logger.warning(f"[ARTIFACT:SAVE:ERROR] type=actions path={actions_file} err={io_err}")

    if has_time and enriched_actions is not None:
        actions_update_file = target_dir / "actions_update.json"
        try:
            actions_update_file.write_text(
                json.dumps(enriched_actions, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            logger.info(f"[ARTIFACT:SAVE] type=actions_update path={actions_update_file}")
        except Exception as io_err:
            logger.warning(
                f"[ARTIFACT:SAVE:ERROR] type=actions_update path={actions_update_file} err={io_err}"
            )

    cost_time = round(time.perf_counter() - start_time, 2)
    user_output_count = sum(1 for act in merged_actions if act.get("origin") == "user")
    ai_output_count = sum(1 for act in merged_actions if act.get("origin") == "ai")
    merged_count = max(0, len(user_actions) + len(ai_actions) - len(merged_actions))
    logger.info(
        "[ACTIONS:COUNTS] user_input=%d user_output=%d ai_output=%d merged=%d dropped=%d fallback=%d",
        len(actions_text),
        user_output_count,
        ai_output_count,
        merged_count,
        len(coverage.dropped),
        user_fallback_count,
    )
    logger.info(
        f"[ACTIONS:DONE] req_id={req_id} count={len(merged_actions)} "
        f"calendar={has_time} dur={cost_time:.2f}s file={target_file_name}"
    )

    # 控制台实时输出剥离外壳后的最终平铺待办 JSON 数组
    print(
        f"\n[ACTIONS:RESULT] req_id={req_id} count={len(target_actions)} "
        f"file={target_file_name}:\n"
        f"{json.dumps(target_actions, ensure_ascii=False, indent=2)}"
    )

    response_data: dict[str, Any] = {
        "code": 0,
        "message": "success",
        "request_id": req_id,
        "data": {
            "text": target_actions,
            "file_name": target_file_name,
        },
        "actions": merged_actions,
        "monitor": {
            "cost_time": cost_time,
            "total_count": len(merged_actions),
            "calendar_executed": has_time,
            "user_input_count": len(actions_text),
            "user_output_count": user_output_count,
            "ai_output_count": ai_output_count,
            "merged_count": merged_count,
            "dropped_count": len(coverage.dropped),
            "user_fallback_count": user_fallback_count,
        },
    }
    if has_time and enriched_actions is not None:
        response_data["actions_update"] = enriched_actions

    return response_data
