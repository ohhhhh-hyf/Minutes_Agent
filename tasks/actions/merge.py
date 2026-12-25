"""用户待办 vs 原文 AI 待办去重兼容层（实际实现已拆分至 tasks.actions.dedupe）。"""
from __future__ import annotations

import importlib

import tasks.actions.dedupe.rules as _rules

# 确保 importlib.reload(merge) 时同步刷新 .env 阈值
importlib.reload(_rules)

from tasks.actions.dedupe import (  # noqa: E402
    DEDUPE_PAIRING_SYSTEM_PROMPT,
    merge_user_ai,
    merge_user_ai_async,
)
from tasks.actions.dedupe.rules import (  # noqa: E402
    CONTAINMENT_THRESHOLD,
    DEFAULT_MATCH_THRESHOLD,
    MATCH_THRESHOLD,
    MATCH_THRESHOLD_ENV,
    MIN_CONTAINMENT_LEN,
    REVIEW_THRESHOLD,
)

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
