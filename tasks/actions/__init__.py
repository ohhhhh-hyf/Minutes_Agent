"""tasks.actions package.

提供会议全员待办事项提取及绝对时间回填能力。
"""
from tasks.actions.agent import extract_actions_agent
from tasks.actions.prompts import (
    ACTION_FIELD_SPEC,
    AI_ACTIONS_SYSTEM_PROMPT,
    USER_ACTIONS_SYSTEM_PROMPT,
)

__all__ = [
    "extract_actions_agent",
    "ACTION_FIELD_SPEC",
    "AI_ACTIONS_SYSTEM_PROMPT",
    "USER_ACTIONS_SYSTEM_PROMPT",
]
