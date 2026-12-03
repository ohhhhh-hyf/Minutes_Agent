"""轻量 LLM 语义下标配对模块（含 Python 确定性校验与硬门控复核）。"""
from __future__ import annotations

import json
import logging
from typing import Any

from tasks.actions.dedupe.rules import _deadline_compatible, _owner_compatible

logger = logging.getLogger("agentflow")

DEDUPE_PAIRING_SYSTEM_PROMPT = """你是「待办事项语义去重配对专家」。

【输入】
- user_items：用户通道待办列表，每项含 idx、title、item、owner、deadline；
- ai_items：原文通道待办列表，每项含 idx、title、item、owner、deadline。

【配对原则】
1. 同一待办判定：仅当两者核心动作与目标/交付物实质相同（允许口语与书面语、概括与展开的表述差异），且 owner 与 deadline 不冲突时，才配对。
2. 宁可漏配、不可错配：不同交付物、不同阶段（如“编写方案”与“评审方案”）、或 owner/deadline 明显冲突的条目，严禁配对。
3. 一对一约束：每个 user_items 的 idx 和每个 ai_items 的 idx 最多只能各匹配一次。

【输出格式】
仅输出纯 JSON，禁止 Markdown 代码围栏或额外解释：
{"pairs":[[u_idx,a_idx]]}
- u_idx 为 user_items 中的 idx，a_idx 为 ai_items 中的 idx；
- 无重合条目时输出 {"pairs":[]}。"""


def _compact_item(idx: int, action: dict[str, Any]) -> dict[str, Any]:
    return {
        "idx": idx,
        "title": action.get("title"),
        "item": action.get("item"),
        "owner": action.get("owner"),
        "deadline": action.get("deadline"),
    }


def _is_valid_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


async def pair_remaining_with_llm(
    user_items: list[dict[str, Any]],
    ai_items: list[dict[str, Any]],
    remaining_users: list[int],
    remaining_ais: list[int],
    llm_client: Any,
) -> list[tuple[int, int]]:
    """调用轻量 LLM 对剩余条目做下标配对，并经确定性校验后返回合法配对。"""
    payload = {
        "user_items": [_compact_item(idx, user_items[idx]) for idx in remaining_users],
        "ai_items": [_compact_item(idx, ai_items[idx]) for idx in remaining_ais],
    }
    user_prompt = json.dumps(payload, ensure_ascii=False)

    res = await llm_client.chat_json(
        system_prompt=DEDUPE_PAIRING_SYSTEM_PROMPT,
        user_prompt=user_prompt,
        temperature=0.0,
        max_tokens=512,
    )
    if not isinstance(res, dict) or not isinstance(res.get("pairs"), list):
        raise ValueError(f"invalid pairing response: {type(res)}")

    valid_user_set = set(remaining_users)
    valid_ai_set = set(remaining_ais)
    used_users: set[int] = set()
    used_ais: set[int] = set()
    accepted: list[tuple[int, int]] = []

    for pair in res["pairs"]:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            logger.info("[ACTIONS:DEDUPE:LLM_REJECT] user_idx=%s ai_idx=%s reason=invalid_idx", pair, None)
            continue
        u_idx, a_idx = pair[0], pair[1]
        if not _is_valid_int(u_idx) or not _is_valid_int(a_idx):
            logger.info("[ACTIONS:DEDUPE:LLM_REJECT] user_idx=%s ai_idx=%s reason=invalid_idx", u_idx, a_idx)
            continue
        if u_idx not in valid_user_set or a_idx not in valid_ai_set:
            logger.info("[ACTIONS:DEDUPE:LLM_REJECT] user_idx=%s ai_idx=%s reason=invalid_idx", u_idx, a_idx)
            continue
        if u_idx in used_users or a_idx in used_ais:
            logger.info("[ACTIONS:DEDUPE:LLM_REJECT] user_idx=%s ai_idx=%s reason=duplicate_idx", u_idx, a_idx)
            continue

        user, ai = user_items[u_idx], ai_items[a_idx]
        if not _owner_compatible(user, ai):
            logger.info("[ACTIONS:DEDUPE:LLM_REJECT] user_idx=%s ai_idx=%s reason=owner_conflict", u_idx, a_idx)
            continue
        if not _deadline_compatible(user, ai):
            logger.info("[ACTIONS:DEDUPE:LLM_REJECT] user_idx=%s ai_idx=%s reason=deadline_conflict", u_idx, a_idx)
            continue

        used_users.add(u_idx)
        used_ais.add(a_idx)
        accepted.append((u_idx, a_idx))
        logger.info("[ACTIONS:DEDUPE:USER_AI] user_idx=%d ai_idx=%d match=llm", u_idx, a_idx)

    logger.info(
        "[ACTIONS:DEDUPE:LLM_DONE] rem_user=%d rem_ai=%d pairs=%d",
        len(remaining_users),
        len(remaining_ais),
        len(accepted),
    )
    return accepted


__all__ = [
    "DEDUPE_PAIRING_SYSTEM_PROMPT",
    "pair_remaining_with_llm",
]
