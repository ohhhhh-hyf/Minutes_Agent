"""待办跨通道去重子包：Stage 1 精确匹配 -> 轻量 LLM 下标配对（异常降级规则模糊）-> 字段融合。"""
from __future__ import annotations

import logging
from typing import Any

from tasks.actions.dedupe.llm_pairer import DEDUPE_PAIRING_SYSTEM_PROMPT, pair_remaining_with_llm
from tasks.actions.dedupe.rules import (
    CONTAINMENT_THRESHOLD,
    DEFAULT_MATCH_THRESHOLD,
    MATCH_THRESHOLD,
    MATCH_THRESHOLD_ENV,
    MIN_CONTAINMENT_LEN,
    REVIEW_THRESHOLD,
    build_merged_result,
    stage1_exact_match,
    stage2_fuzzy_match,
)

logger = logging.getLogger("agentflow")


def merge_user_ai(
    user_actions: list[dict[str, Any]],
    ai_actions: list[dict[str, Any]],
    match_threshold: float | None = None,
) -> list[dict[str, Any]]:
    """纯规则用户 vs AI 保守去重（同步）。"""
    if not user_actions:
        return [dict(action, origin="ai") for action in ai_actions]
    if not ai_actions:
        return [dict(action, origin="user") for action in user_actions]

    user_items = [dict(action, origin="user") for action in user_actions]
    ai_items = [dict(action, origin="ai") for action in ai_actions]
    matched_ai: set[int] = set()
    matches: dict[int, int] = {}

    stage1_exact_match(user_items, ai_items, matches, matched_ai)
    stage2_fuzzy_match(user_items, ai_items, matches, matched_ai, match_threshold=match_threshold)
    return build_merged_result(user_items, ai_items, matches, matched_ai)


async def merge_user_ai_async(
    user_actions: list[dict[str, Any]],
    ai_actions: list[dict[str, Any]],
    llm_client: Any = None,
    match_threshold: float | None = None,
) -> list[dict[str, Any]]:
    """双通道语义去重：Stage 1 精确匹配 -> 轻量 LLM 下标配对（失败降级规则模糊）-> 字段融合。"""
    if not user_actions:
        return [dict(action, origin="ai") for action in ai_actions]
    if not ai_actions:
        return [dict(action, origin="user") for action in user_actions]

    user_items = [dict(action, origin="user") for action in user_actions]
    ai_items = [dict(action, origin="ai") for action in ai_actions]
    matched_ai: set[int] = set()
    matches: dict[int, int] = {}

    stage1_exact_match(user_items, ai_items, matches, matched_ai)

    remaining_users = [i for i in range(len(user_items)) if i not in matches]
    remaining_ais = [i for i in range(len(ai_items)) if i not in matched_ai]

    if remaining_users and remaining_ais:
        if llm_client is not None:
            try:
                pairs = await pair_remaining_with_llm(
                    user_items, ai_items, remaining_users, remaining_ais, llm_client
                )
                for u_idx, a_idx in pairs:
                    matches[u_idx] = a_idx
                    matched_ai.add(a_idx)
            except Exception as exc:
                logger.warning("[ACTIONS:DEDUPE:LLM_FALLBACK] err=%s", exc)
                stage2_fuzzy_match(
                    user_items,
                    ai_items,
                    matches,
                    matched_ai,
                    match_threshold=match_threshold,
                )
        else:
            stage2_fuzzy_match(
                user_items,
                ai_items,
                matches,
                matched_ai,
                match_threshold=match_threshold,
            )

    return build_merged_result(user_items, ai_items, matches, matched_ai)


__all__ = [
    "CONTAINMENT_THRESHOLD",
    "DEDUPE_PAIRING_SYSTEM_PROMPT",
    "DEFAULT_MATCH_THRESHOLD",
    "MATCH_THRESHOLD",
    "MATCH_THRESHOLD_ENV",
    "MIN_CONTAINMENT_LEN",
    "REVIEW_THRESHOLD",
    "merge_user_ai",
    "merge_user_ai_async",
]
