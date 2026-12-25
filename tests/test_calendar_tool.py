"""会议开始时间严格契约单元测试：
覆盖 normalize_meeting_start 的合法输入、空值归一化与各类非法输入（含不存在的日期）。
"""
import sys
from pathlib import Path

DEMO_ROOT = Path(__file__).resolve().parent.parent
if str(DEMO_ROOT) not in sys.path:
    sys.path.insert(0, str(DEMO_ROOT))

import pytest

from infra.calendar.tool import MeetingTimeFormatError, normalize_meeting_start


def test_meeting_time_format_error_is_value_error():
    """MeetingTimeFormatError 必须是 ValueError 子类，便于上层按 ValueError 兜底。"""
    assert issubclass(MeetingTimeFormatError, ValueError)


@pytest.mark.parametrize(
    "raw, expected",
    [
        # 仅接受 'YYYY-MM-DD HH:MM'，补齐秒并绑定 +08:00
        ("2026-11-13 14:00", "2026-11-13T14:00:00+08:00"),
        # 仅接受 'YYYY-MM-DD HH:MM:SS'
        ("2026-11-13 14:00:00", "2026-11-13T14:00:00+08:00"),
        # 前后空白先 strip 再校验
        ("  2026-11-13 14:00  ", "2026-11-13T14:00:00+08:00"),
        # 跨天/跨年边界
        ("2026-01-01 00:00", "2026-01-01T00:00:00+08:00"),
        ("2026-12-31 23:59:59", "2026-12-31T23:59:59+08:00"),
        # 闰年合法日期
        ("2024-02-29 08:30", "2024-02-29T08:30:00+08:00"),
    ],
)
def test_normalize_meeting_start_valid(raw: str, expected: str):
    """合法输入必须归一化为精确的 YYYY-MM-DDTHH:MM:SS+08:00 字符串。"""
    assert normalize_meeting_start(raw) == expected


@pytest.mark.parametrize("raw", ["", "   ", None])
def test_normalize_meeting_start_empty_returns_empty(raw):
    """空串 / 纯空白 / None 统一返回空串，表示未提供会议时间（态 B）。"""
    assert normalize_meeting_start(raw) == ""


@pytest.mark.parametrize(
    "raw",
    [
        # 斜杠日期
        "2026/11/13 14:00",
        # 纯日期
        "2026-11-13",
        # ISO T 分隔
        "2026-11-13T14:00:00",
        # 带 UTC 时区后缀
        "2026-11-13 14:00:00Z",
        # 带 +08:00 时区偏移
        "2026-11-13 14:00+08:00",
        "2026-11-13T14:00:00+08:00",
        # 中文日期
        "2026年11月13日 14:00",
        # 纯时间
        "14:00",
        # 非零填充
        "2026-1-3 9:00",
        "2026-01-3 09:00",
        # 形态合法但日期不存在
        "2026-02-30 10:00",
        "2026-13-01 10:00",
        "2026-11-13 24:00",
        "2026-11-13 14:60",
        "2026-11-13 14:00:60",
    ],
)
def test_normalize_meeting_start_invalid_raises(raw: str):
    """所有非法格式/非法日期都必须抛 MeetingTimeFormatError，不得静默降级。"""
    with pytest.raises(MeetingTimeFormatError):
        normalize_meeting_start(raw)
