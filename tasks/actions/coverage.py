"""用户通道覆盖校验（只审计，不修复）。

对 actions_text 的每个元素，判断是否存在至少一条 user action 能代表它。
未覆盖的元素只记录日志与计数，不修改模型输出。
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

MIN_SUBSTRING_LEN = 4
JACCARD_THRESHOLD = 0.50
OVERLAP_THRESHOLD = 0.50
CHAR_COVERAGE_THRESHOLD = 0.60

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


def _norm(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).strip().lower()
    if not text:
        return ""
    text = _TIME_RE.sub("", text)
    text = _FILLER_RE.sub("", text)
    return _PUNCT_RE.sub("", text)


def _ngrams(text: str, n: int) -> set[str]:
    if not text:
        return set()
    if len(text) <= n:
        return {text}
    return {text[i : i + n] for i in range(len(text) - n + 1)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    union = a | b
    return len(a & b) / len(union) if union else 0.0


def _longest_common_substring(a: str, b: str) -> int:
    if not a or not b:
        return 0
    return SequenceMatcher(None, a, b).find_longest_match(0, len(a), 0, len(b)).size


def _is_covered(input_text: str, action_text: str) -> bool:
    a, b = _norm(input_text), _norm(action_text)
    if not a or not b:
        return False
    if _longest_common_substring(a, b) >= MIN_SUBSTRING_LEN:
        return True
    if _jaccard(_ngrams(a, 2), _ngrams(b, 2)) >= JACCARD_THRESHOLD:
        return True
    if _jaccard(_ngrams(a, 3), _ngrams(b, 3)) >= OVERLAP_THRESHOLD:
        return True
    if len(a) >= MIN_SUBSTRING_LEN:
        chars_a, chars_b = set(a), set(b)
        if chars_a and (len(chars_a & chars_b) / len(chars_a)) >= CHAR_COVERAGE_THRESHOLD:
            return True
    return False


@dataclass
class CoverageResult:
    """覆盖校验结果（只审计）。"""

    covered: list[int] = field(default_factory=list)
    dropped: list[int] = field(default_factory=list)


def check_user_coverage(
    inputs: list[str], actions: list[dict[str, Any]]
) -> CoverageResult:
    """逐条检查 actions_text 是否被 user actions 代表。"""
    result = CoverageResult()
    action_texts = [str(action.get("item") or action.get("title") or "") for action in actions]
    for idx, text in enumerate(inputs):
        if any(_is_covered(text, action_text) for action_text in action_texts):
            result.covered.append(idx)
        else:
            result.dropped.append(idx)
    return result


__all__ = [
    "CoverageResult",
    "JACCARD_THRESHOLD",
    "MIN_SUBSTRING_LEN",
    "OVERLAP_THRESHOLD",
    "check_user_coverage",
]
