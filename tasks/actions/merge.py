"""用户待办 vs 原文 AI 待办的保守去重。

设计原则：
- 只做用户 vs AI 去重；用户内部拆分/合并由模型完成；
- owner / deadline 硬门控；
- 精确哈希 + 保守模糊匹配；
- 宁可重复，不可错并。
"""
from __future__ import annotations

import logging
import os
import re
import unicodedata
from difflib import SequenceMatcher
from typing import Any

# 触发项目根目录 .env 加载，确保阈值可配置
import infra.llm.config  # noqa: F401

logger = logging.getLogger("agentflow")

MATCH_THRESHOLD_ENV = "ACTIONS_DEDUPE_MATCH_THRESHOLD"
DEFAULT_MATCH_THRESHOLD = 0.85
CONTAINMENT_THRESHOLD = 0.60
MIN_CONTAINMENT_LEN = 4
REVIEW_THRESHOLD = 0.70

_PUNCT_RE = re.compile(r"[\s，。；：、！？,.;:!?（）()\[\]【】《》\"'“”‘’\-—_/\\|]+")
_PAREN_RE = re.compile(r"[（(][^）)]*[）)]")
_OWNER_SPLIT_RE = re.compile(r"[、,，/&和与]+")
_WEEK_RE = re.compile(r"(星期|礼拜)([一二三四五六日天])")
_TIME_RE = re.compile(
    r"(今天|明天|后天|大后天|昨天|前天|本周|下周|上周|这周|周末|"
    r"月底|月初|季度末|季度初|年底|年初|"
    r"上午|中午|下午|晚上|下班前|会前|会后|尽快|待定|"
    r"周[一二三四五六日天]|星期[一二三四五六日天]|礼拜[一二三四五六日天]|"
    r"\d{1,2}月\d{1,2}[号日]|\d{1,2}[号日]|\d{1,2}点\d{0,2}分?|"
    r"Q[1-4]|\d+个工作日|\d+天(后|内|前)?)"
)
_FILLER_RE = re.compile(r"(请|帮忙|记得|务必|需要|一下|麻烦)")


def _read_match_threshold() -> float:
    raw = os.getenv(MATCH_THRESHOLD_ENV, str(DEFAULT_MATCH_THRESHOLD))
    try:
        value = float(raw)
    except (TypeError, ValueError):
        logger.warning(
            "[ACTIONS:DEDUPE:CONFIG] invalid %s=%r, fallback=%.2f",
            MATCH_THRESHOLD_ENV,
            raw,
            DEFAULT_MATCH_THRESHOLD,
        )
        return DEFAULT_MATCH_THRESHOLD
    if not 0.0 <= value <= 1.0:
        logger.warning(
            "[ACTIONS:DEDUPE:CONFIG] out-of-range %s=%r, fallback=%.2f",
            MATCH_THRESHOLD_ENV,
            raw,
            DEFAULT_MATCH_THRESHOLD,
        )
        return DEFAULT_MATCH_THRESHOLD
    return value


MATCH_THRESHOLD = _read_match_threshold()


def _norm_text(value: Any, owner_tokens: tuple[str, ...] = ()) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).strip().lower()
    if not text:
        return ""
    text = _TIME_RE.sub("", text)
    text = _FILLER_RE.sub("", text)
    text = _PUNCT_RE.sub("", text)
    for tok in owner_tokens:
        if len(tok) >= 2:
            text = text.replace(tok, "")
    return text


def _norm_owner_tokens(value: Any) -> set[str]:
    text = unicodedata.normalize("NFKC", str(value or "")).strip().lower()
    if not text:
        return set()
    text = _PAREN_RE.sub("", text)
    tokens: set[str] = set()
    for part in _OWNER_SPLIT_RE.split(text):
        cleaned = _PUNCT_RE.sub("", part)
        if not cleaned or cleaned in ("null", "none", "未指定", "待定"):
            continue
        if cleaned.endswith("团队") and len(cleaned) > 2:
            cleaned = cleaned[:-2] + "组"
        tokens.add(cleaned)
    return tokens


def _norm_deadline(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).strip().lower()
    if text in ("null", "none", "未指定", "待定"):
        return ""
    text = _WEEK_RE.sub(r"周\2", text)
    return _PUNCT_RE.sub("", text)


def _bigrams(text: str) -> set[str]:
    if not text:
        return set()
    if len(text) == 1:
        return {text}
    return {text[i : i + 2] for i in range(len(text) - 1)}


def _bigram_jaccard(a: str, b: str) -> float:
    ga, gb = _bigrams(a), _bigrams(b)
    if not ga or not gb:
        return 0.0
    inter = len(ga & gb)
    union = len(ga | gb)
    return inter / union if union else 0.0


def _difflib_ratio(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def _containment_ratio(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if min(len(a), len(b)) < MIN_CONTAINMENT_LEN:
        return 0.0
    if a in b or b in a:
        return min(len(a), len(b)) / max(len(a), len(b))
    return 0.0


def _score(a: str, b: str) -> float:
    return max(_difflib_ratio(a, b), _bigram_jaccard(a, b), _containment_ratio(a, b))


def _owner_compatible(user: dict[str, Any], ai: dict[str, Any]) -> bool:
    u_tokens = _norm_owner_tokens(user.get("owner"))
    a_tokens = _norm_owner_tokens(ai.get("owner"))
    if not u_tokens or not a_tokens:
        return True
    if u_tokens & a_tokens:
        return True
    return any(
        (ut in at or at in ut)
        for ut in u_tokens
        for at in a_tokens
        if min(len(ut), len(at)) >= 2
    )


def _deadline_compatible(user: dict[str, Any], ai: dict[str, Any]) -> bool:
    user_deadline = _norm_deadline(user.get("deadline"))
    ai_deadline = _norm_deadline(ai.get("deadline"))
    if not user_deadline or not ai_deadline:
        return True
    return user_deadline in ai_deadline or ai_deadline in user_deadline


def _is_empty(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _merge_fields(user: dict[str, Any], ai: dict[str, Any]) -> dict[str, Any]:
    merged = dict(user)
    merged["origin"] = "user"

    # item / title 保留用户版本
    # owner：优先保留信息更全的一方
    u_owner, a_owner = user.get("owner"), ai.get("owner")
    if _is_empty(u_owner) and not _is_empty(a_owner):
        merged["owner"] = a_owner
    elif not _is_empty(u_owner) and not _is_empty(a_owner):
        u_str, a_str = str(u_owner).strip(), str(a_owner).strip()
        if len(a_str) > len(u_str):
            merged["owner"] = a_str

    # deadline：互为包含时保留更长更精确的时间原词
    u_dl, a_dl = user.get("deadline"), ai.get("deadline")
    if _is_empty(u_dl) and not _is_empty(a_dl):
        merged["deadline"] = a_dl
    elif not _is_empty(u_dl) and not _is_empty(a_dl):
        u_norm_dl, a_norm_dl = _norm_deadline(u_dl), _norm_deadline(a_dl)
        if u_norm_dl != a_norm_dl and len(a_norm_dl) > len(u_norm_dl) and u_norm_dl in a_norm_dl:
            merged["deadline"] = a_dl

    # acceptance_criteria / dependency：互补，不同且互不包含则拼接
    for field in ("acceptance_criteria", "dependency"):
        u_val, a_val = user.get(field), ai.get(field)
        if _is_empty(u_val) and not _is_empty(a_val):
            merged[field] = a_val
        elif not _is_empty(u_val) and not _is_empty(a_val):
            u_str, a_str = str(u_val).strip(), str(a_val).strip()
            if u_str == a_str or a_str in u_str:
                merged[field] = u_str
            elif u_str in a_str:
                merged[field] = a_str
            else:
                merged[field] = f"{u_str}；{a_str}"

    collaborators: list[str] = []
    for source in (user.get("collaborators"), ai.get("collaborators")):
        if isinstance(source, list):
            for value in source:
                text = str(value).strip()
                if text and text not in collaborators:
                    collaborators.append(text)
    merged["collaborators"] = collaborators
    return merged


def merge_user_ai(
    user_actions: list[dict[str, Any]],
    ai_actions: list[dict[str, Any]],
    match_threshold: float | None = None,
) -> list[dict[str, Any]]:
    """用户 vs AI 保守去重。

    返回顺序：用户条目（按输入顺序）在前，未匹配的 AI 条目（按输入顺序）在后。
    """
    if not user_actions:
        return [dict(action, origin="ai") for action in ai_actions]
    if not ai_actions:
        return [dict(action, origin="user") for action in user_actions]

    threshold = MATCH_THRESHOLD if match_threshold is None else float(match_threshold)
    if not 0.0 <= threshold <= 1.0:
        logger.warning(
            "[ACTIONS:DEDUPE:CONFIG] match_threshold=%r out-of-range, fallback=%.2f",
            threshold,
            MATCH_THRESHOLD,
        )
        threshold = MATCH_THRESHOLD

    user_items = [dict(action, origin="user") for action in user_actions]
    ai_items = [dict(action, origin="ai") for action in ai_actions]

    matched_ai: set[int] = set()
    matches: dict[int, int] = {}

    # Stage 1：精确匹配（item 或 title 任一精确相等）
    exact_item_index: dict[str, list[int]] = {}
    exact_title_index: dict[str, list[int]] = {}
    for ai_idx, ai in enumerate(ai_items):
        a_tokens = tuple(_norm_owner_tokens(ai.get("owner")))
        if key := _norm_text(ai.get("item"), a_tokens):
            exact_item_index.setdefault(key, []).append(ai_idx)
        if t_key := _norm_text(ai.get("title"), a_tokens):
            exact_title_index.setdefault(t_key, []).append(ai_idx)

    for user_idx, user in enumerate(user_items):
        u_tokens = tuple(_norm_owner_tokens(user.get("owner")))
        u_item_key = _norm_text(user.get("item"), u_tokens)
        u_title_key = _norm_text(user.get("title"), u_tokens)
        candidate_ai_indices: list[int] = []
        if u_item_key:
            candidate_ai_indices.extend(exact_item_index.get(u_item_key, []))
        if u_title_key:
            for idx in exact_title_index.get(u_title_key, []):
                if idx not in candidate_ai_indices:
                    candidate_ai_indices.append(idx)

        for ai_idx in candidate_ai_indices:
            if ai_idx in matched_ai:
                continue
            if _owner_compatible(user, ai_items[ai_idx]) and _deadline_compatible(
                user, ai_items[ai_idx]
            ):
                matches[user_idx] = ai_idx
                matched_ai.add(ai_idx)
                logger.info(
                    "[ACTIONS:DEDUPE:USER_AI] user_idx=%d ai_idx=%d match=exact",
                    user_idx,
                    ai_idx,
                )
                break

    # Stage 2：保守模糊匹配（同时比对 item 与 title 取高分）
    remaining_users = [i for i in range(len(user_items)) if i not in matches]
    remaining_ais = [i for i in range(len(ai_items)) if i not in matched_ai]
    candidates: list[tuple[float, int, int]] = []
    for user_idx in remaining_users:
        for ai_idx in remaining_ais:
            user, ai = user_items[user_idx], ai_items[ai_idx]
            if not _owner_compatible(user, ai) or not _deadline_compatible(user, ai):
                continue
            shared_owner_tokens = tuple(
                _norm_owner_tokens(user.get("owner")) | _norm_owner_tokens(ai.get("owner"))
            )
            u_item = _norm_text(user.get("item"), shared_owner_tokens)
            a_item = _norm_text(ai.get("item"), shared_owner_tokens)
            u_title = _norm_text(user.get("title"), shared_owner_tokens)
            a_title = _norm_text(ai.get("title"), shared_owner_tokens)

            score = max(_score(u_item, a_item), _score(u_title, a_title))
            containment = max(
                _containment_ratio(u_item, a_item), _containment_ratio(u_title, a_title)
            )
            if containment >= CONTAINMENT_THRESHOLD or score >= threshold:
                candidates.append((score, user_idx, ai_idx))
            elif score >= REVIEW_THRESHOLD:
                logger.info(
                    "[ACTIONS:DEDUPE:GRAY] user_idx=%d ai_idx=%d score=%.3f",
                    user_idx,
                    ai_idx,
                    score,
                )

    candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
    for score, user_idx, ai_idx in candidates:
        if user_idx in matches or ai_idx in matched_ai:
            continue
        matches[user_idx] = ai_idx
        matched_ai.add(ai_idx)
        logger.info(
            "[ACTIONS:DEDUPE:USER_AI] user_idx=%d ai_idx=%d match=fuzzy score=%.3f",
            user_idx,
            ai_idx,
            score,
        )

    # 输出：用户顺序在前，AI-only 在后
    result: list[dict[str, Any]] = []
    for user_idx, user in enumerate(user_items):
        if user_idx in matches:
            result.append(_merge_fields(user, ai_items[matches[user_idx]]))
        else:
            result.append(dict(user, origin="user"))
    for ai_idx, ai in enumerate(ai_items):
        if ai_idx not in matched_ai:
            result.append(dict(ai, origin="ai"))
    return result


__all__ = [
    "CONTAINMENT_THRESHOLD",
    "DEFAULT_MATCH_THRESHOLD",
    "MATCH_THRESHOLD",
    "MATCH_THRESHOLD_ENV",
    "REVIEW_THRESHOLD",
    "merge_user_ai",
]
