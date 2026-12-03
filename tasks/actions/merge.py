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
REVIEW_THRESHOLD = 0.70

_PUNCT_RE = re.compile(r"[\s，。；：、！？,.;:!?（）()\[\]【】《》\"'“”‘’\-—_/\\|]+")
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


def _norm_text(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).strip().lower()
    if not text:
        return ""
    text = _TIME_RE.sub("", text)
    text = _FILLER_RE.sub("", text)
    text = _PUNCT_RE.sub("", text)
    return text


def _norm_owner(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).strip().lower()
    text = _PUNCT_RE.sub("", text)
    if text in ("null", "none", "未指定", "待定"):
        return ""
    return text


def _norm_deadline(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).strip().lower()
    if text in ("null", "none", "未指定", "待定"):
        return ""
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
    if a in b or b in a:
        return min(len(a), len(b)) / max(len(a), len(b))
    return 0.0


def _score(a: str, b: str) -> float:
    return max(_difflib_ratio(a, b), _bigram_jaccard(a, b), _containment_ratio(a, b))


def _owner_compatible(user: dict[str, Any], ai: dict[str, Any]) -> bool:
    user_owner, ai_owner = _norm_owner(user.get("owner")), _norm_owner(ai.get("owner"))
    if not user_owner or not ai_owner:
        return True
    return user_owner == ai_owner


def _deadline_compatible(user: dict[str, Any], ai: dict[str, Any]) -> bool:
    user_deadline, ai_deadline = _norm_deadline(user.get("deadline")), _norm_deadline(ai.get("deadline"))
    if not user_deadline or not ai_deadline:
        return True
    return user_deadline == ai_deadline


def _is_empty(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _merge_fields(user: dict[str, Any], ai: dict[str, Any]) -> dict[str, Any]:
    merged = dict(user)
    merged["origin"] = "user"

    # item / title 保留用户版本
    for field in ("owner", "deadline", "acceptance_criteria", "dependency"):
        user_value = user.get(field)
        ai_value = ai.get(field)
        if _is_empty(user_value) and not _is_empty(ai_value):
            merged[field] = ai_value
        elif (
            not _is_empty(user_value)
            and not _is_empty(ai_value)
            and str(user_value).strip() != str(ai_value).strip()
        ):
            logger.info(
                "[ACTIONS:DEDUPE:CONFLICT] field=%s user=%r ai=%r chosen=user",
                field,
                user_value,
                ai_value,
            )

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

    # Stage 1：精确匹配
    exact_index: dict[str, list[int]] = {}
    for ai_idx, ai in enumerate(ai_items):
        key = _norm_text(ai.get("item") or ai.get("title"))
        if key:
            exact_index.setdefault(key, []).append(ai_idx)

    for user_idx, user in enumerate(user_items):
        key = _norm_text(user.get("item") or user.get("title"))
        if not key:
            continue
        for ai_idx in exact_index.get(key, []):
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

    # Stage 2：保守模糊匹配
    remaining_users = [i for i in range(len(user_items)) if i not in matches]
    remaining_ais = [i for i in range(len(ai_items)) if i not in matched_ai]
    candidates: list[tuple[float, int, int]] = []
    for user_idx in remaining_users:
        for ai_idx in remaining_ais:
            user, ai = user_items[user_idx], ai_items[ai_idx]
            if not _owner_compatible(user, ai) or not _deadline_compatible(user, ai):
                continue
            user_text = _norm_text(user.get("item") or user.get("title"))
            ai_text = _norm_text(ai.get("item") or ai.get("title"))
            score = _score(user_text, ai_text)
            containment = _containment_ratio(user_text, ai_text)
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
