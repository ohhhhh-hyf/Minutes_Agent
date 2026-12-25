"""阶段五单元自测：Calendar 绝对时间解析、待办提取 Agent 与时间回填集成。"""
import asyncio
import json
import logging
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

DEMO_ROOT = Path(__file__).resolve().parent.parent
if str(DEMO_ROOT) not in sys.path:
    sys.path.insert(0, str(DEMO_ROOT))

import pytest
from infra.calendar.enrich import _format_iso_deadline, enrich_actions_deadlines
from infra.calendar.fast_path import try_fast_extract
from infra.calendar.tool import MeetingTimeFormatError, resolve_deadline
from tasks.actions.agent import (
    STANDARD_ACTION_FIELDS,
    build_ai_actions_message,
    build_user_actions_message,
    extract_actions_agent,
    normalize_action_item,
)
from tasks.actions.prompts import (
    ACTION_FIELD_SPEC,
    AI_ACTIONS_SYSTEM_PROMPT,
    USER_ACTIONS_SYSTEM_PROMPT,
)


def test_calendar_fast_path_and_tool():
    """测试 Fast-Path 规则匹配与确定性日历工具计算。"""
    # 锚点：2026-10-30 10:00:00 (周五)
    anchor = "2026-10-30 10:00:00"

    # 1. 明天18:00
    ir_tomorrow = try_fast_extract(0, "明天18:00")
    assert ir_tomorrow is not None
    assert ir_tomorrow.status == "resolved"
    res_tomorrow = resolve_deadline(anchor, ir_tomorrow)
    assert res_tomorrow.deadline == "2026/10/31 18:00"
    assert res_tomorrow.kind == "datetime"

    # 2. 下周五
    ir_next_fri = try_fast_extract(1, "下周五")
    assert ir_next_fri is not None
    assert ir_next_fri.status == "resolved"
    res_next_fri = resolve_deadline(anchor, ir_next_fri)
    assert res_next_fri.deadline == "2026/11/06"
    assert res_next_fri.kind == "date"

    # 3. 本月底
    ir_month_end = try_fast_extract(2, "本月底")
    assert ir_month_end is not None
    assert ir_month_end.status == "resolved"
    res_month_end = resolve_deadline(anchor, ir_month_end)
    assert res_month_end.deadline == "2026/10/31"

    # 4. 尽快 (无明确时间)
    ir_asap = try_fast_extract(3, "尽快处理")
    assert ir_asap is not None
    assert ir_asap.status == "none"
    res_asap = resolve_deadline(anchor, ir_asap)
    assert res_asap.deadline is None


def test_enrich_actions_deadlines_batch():
    """测试待办事项 1:1 绝对时间批量回填。"""
    actions = [
        {"title": "任务1", "deadline": "明天18:00"},
        {"title": "任务2", "deadline": "下周五"},
        {"title": "任务3", "deadline": "尽快"},
        {"title": "任务4", "deadline": None},
    ]

    async def _test():
        res = await enrich_actions_deadlines(
            actions=actions,
            meeting_start_time="2026-10-30 10:00:00",
            use_fast_path=True,
        )
        assert len(res) == 4

        # 任务1：明天18:00
        assert res[0]["deadline_raw"] == "明天18:00"
        assert res[0]["deadline_display"] == "2026/10/31 18:00"
        assert res[0]["deadline"] == "2026-10-31T18:00:00+08:00"

        # 任务2：下周五
        assert res[1]["deadline_raw"] == "下周五"
        assert res[1]["deadline_display"] == "2026/11/06"
        assert res[1]["deadline"] == "2026-11-06T18:00:00+08:00"

        # 任务3：尽快 -> None
        assert res[2]["deadline_raw"] == "尽快"
        assert res[2]["deadline"] is None

        # 任务4：None -> None
        assert res[3]["deadline_raw"] is None
        assert res[3]["deadline"] is None

    asyncio.run(_test())


def test_format_iso_deadline_specific_datetime():
    """具体日期时间 -> 归一化为 YYYY-MM-DDTHH:MM:SS+08:00。"""
    # HH:MM 自动补齐秒
    assert _format_iso_deadline({"deadline": "2026/10/31 18:00"}) == "2026-10-31T18:00:00+08:00"
    # 已含秒的具体时刻保持不变
    assert _format_iso_deadline({"deadline": "2026/10/31 18:00:00"}) == "2026-10-31T18:00:00+08:00"
    # 斜杠日期统一替换为短横线
    assert _format_iso_deadline({"deadline": "2026/01/01 00:00"}) == "2026-01-01T00:00:00+08:00"


def test_format_iso_deadline_pure_date_defaults_to_18():
    """纯日期且无 time_slot -> 默认 18:00:00 并绑定 +08:00。"""
    assert _format_iso_deadline({"deadline": "2026/11/06"}) == "2026-11-06T18:00:00+08:00"
    assert _format_iso_deadline({"deadline": "2026/11/06", "time_slot": None}) == "2026-11-06T18:00:00+08:00"


@pytest.mark.parametrize(
    "slot,expected_time",
    [
        ("上午", "12:00:00"),
        ("中午", "13:00:00"),
        ("下午", "18:00:00"),
        ("下班前", "18:00:00"),
        ("晚上", "23:59:59"),
    ],
)
def test_format_iso_deadline_time_slot_mapping(slot, expected_time):
    """纯日期 + time_slot -> 映射到对应时刻并绑定 +08:00。"""
    assert (
        _format_iso_deadline({"deadline": "2026/11/06", "time_slot": slot})
        == f"2026-11-06T{expected_time}+08:00"
    )


def test_format_iso_deadline_none_cases():
    """无 deadline / 空值 -> None（不产生时间戳）。"""
    assert _format_iso_deadline({}) is None
    assert _format_iso_deadline({"deadline": None}) is None
    assert _format_iso_deadline({"deadline": ""}) is None


def test_normalize_action_item():
    """测试 7 字段规范化与无责任人条目过滤。"""
    # 正常完整项
    valid_raw = {
        "title": "架构压测",
        "item": "组织核心链路压测",
        "owner": "张三",
        "deadline": "下周五",
        "collaborators": ["李四", "王五"],
        "acceptance_criteria": "TPS > 5000",
        "dependency": "部署完成",
    }
    norm = normalize_action_item(valid_raw)
    assert norm is not None
    assert norm["title"] == "架构压测"
    assert norm["owner"] == "张三"
    assert norm["collaborators"] == ["李四", "王五"]
    # 默认 origin="ai"，返回值需携带 origin 标记
    assert norm["origin"] == "ai"

    # 缺少责任人 -> 严格过滤为 None
    invalid_no_owner = {
        "title": "泛泛讨论",
        "item": "大家要重视安全",
        "owner": None,
    }
    assert normalize_action_item(invalid_no_owner) is None

    # 事项正文为空 -> 过滤
    invalid_no_item = {
        "title": "空任务",
        "item": "",
        "owner": "张三",
    }
    assert normalize_action_item(invalid_no_item) is None


@pytest.mark.parametrize(
    "owner",
    [None, "", "   ", "null", "none", "未指定", "待定"],
)
def test_normalize_action_item_ai_requires_owner(owner):
    """origin="ai"：owner 缺失/空/占位符 -> 严格过滤为 None。"""
    raw = {"title": "安全巡检", "item": "组织安全巡检", "owner": owner}
    assert normalize_action_item(raw, origin="ai") is None


def test_normalize_action_item_user_owner_optional():
    """origin="user"：owner 可为空，条目保留且 owner=None，origin 标记为 user。"""
    raw = {"title": "提交测试报告", "item": "提交测试报告", "owner": None}
    norm = normalize_action_item(raw, origin="user")
    assert norm is not None
    assert norm["owner"] is None
    assert norm["origin"] == "user"
    assert norm["item"] == "提交测试报告"


def test_normalize_action_item_user_title_item_fallback():
    """origin="user"：item 缺失回退 title；title 缺失取 item 前 12 字。"""
    # item 缺失，回退 title
    raw_item_missing = {"title": "整理测试文档", "owner": None}
    norm_a = normalize_action_item(raw_item_missing, origin="user")
    assert norm_a is not None
    assert norm_a["item"] == "整理测试文档"
    assert norm_a["title"] == "整理测试文档"

    # title 缺失，取 item 前 12 字
    raw_title_missing = {"item": "这是一个很长的待办事项描述内容", "owner": None}
    norm_b = normalize_action_item(raw_title_missing, origin="user")
    assert norm_b is not None
    assert norm_b["title"] == raw_title_missing["item"][:12]
    assert norm_b["item"] == raw_title_missing["item"]

    # item / title 均为空 -> 过滤
    assert normalize_action_item({"title": "", "item": "", "owner": None}, origin="user") is None


def test_normalize_action_item_invalid_origin_raises():
    """origin 非 user/ai -> ValueError。"""
    with pytest.raises(ValueError, match="origin"):
        normalize_action_item({"title": "x", "item": "x", "owner": "张三"}, origin="robot")


def test_standard_action_fields_contains_origin():
    """标准字段集合已纳入 origin。"""
    assert "origin" in STANDARD_ACTION_FIELDS


def test_build_actions_user_message_and_prompt():
    """测试原文通道消息组装、用户通道数组序列化与非法 key 拦截。"""
    # 0. 两通道共享字段规范，但 System Prompt 各自独立
    assert "【字段规范】" in ACTION_FIELD_SPEC
    assert ACTION_FIELD_SPEC in AI_ACTIONS_SYSTEM_PROMPT
    assert ACTION_FIELD_SPEC in USER_ACTIONS_SYSTEM_PROMPT
    assert "会议待办事项提取专家" in AI_ACTIONS_SYSTEM_PROMPT
    assert "用户标记待办结构化专家" in USER_ACTIONS_SYSTEM_PROMPT

    texts = {
        "actions_text": ["张三提到下周五前完成方案"],
        "keypoints": "核心重点保障系统不崩",
        "notes": "划线：李四承诺明天给反馈",
        "vision_info": "架构拓扑图显示支持5000TPS",
    }

    # 1. 原文通道：包含 transcript + 三类辅助块，且排除 actions_text
    ai_msg = build_ai_actions_message("会议讨论...", texts=texts)
    assert "【会议原文】" in ai_msg
    assert "【用户核心关键点】" in ai_msg
    assert "【用户划线原话与笔记】" in ai_msg
    assert "【视觉信息参考(OCR)】" in ai_msg
    assert "核心重点保障系统不崩" in ai_msg
    assert "架构拓扑图显示支持5000TPS" in ai_msg
    # actions_text 内容及用户通道标题不得出现在原文通道消息中
    assert "张三提到下周五前完成方案" not in ai_msg
    assert "【用户标记待办原文】" not in ai_msg

    # 2. 用户通道：数组序列化为 JSON，且不含 transcript
    user_msg = build_user_actions_message(
        ["1. EPC需提供合同确认函", "  2. 完成预算审批  "]
    )
    assert "【用户标记待办原文】" in user_msg
    assert "会议讨论..." not in user_msg
    # 元素被 strip 后以 JSON 数组形式呈现
    assert '["1. EPC需提供合同确认函", "2. 完成预算审批"]' in user_msg

    # 3. 原文通道：未知 key 别名必须报错
    with pytest.raises(ValueError, match="仅支持"):
        build_ai_actions_message("会议讨论...", texts={"candidate_actions": "待办"})

    # 4. 用户通道：非数组输入必须报错
    with pytest.raises(ValueError, match="非空字符串组成的数组"):
        build_user_actions_message("not-a-list")


def test_extract_actions_agent_mock_dual_states(tmp_path: Path):
    """测试 Actions Agent 双态分支流程：
    态 A：传时间 -> 调 Calendar，产出并落盘 actions + actions_update
    态 B：不传时间 -> 跳过 Calendar，产出并落盘 actions (无 actions_update)
    """
    mock_llm_response = {
        "actions": [
            {
                "title": "支付链路压测",
                "item": "组织开展核心交易链路基准压测，输出性能评估报告",
                "owner": "张三",
                "deadline": "明天18:00",
                "collaborators": ["李四"],
                "acceptance_criteria": "TPS 突破 5000",
                "dependency": None,
            },
            {
                "title": "营销预算审批",
                "item": "提交 Q4 华东投放预算申请流程",
                "owner": "王五",
                "deadline": "下周五",
                "collaborators": [],
                "acceptance_criteria": "完成财务线上签批",
                "dependency": "方案评审通过",
            },
            {
                "title": "无效项无责任人",
                "item": "大家要多沟通",
                "owner": None,
            },
        ]
    }

    mock_client = MagicMock()
    mock_client.chat_json = AsyncMock(return_value=mock_llm_response)

    async def _test():
        # ── 1. 态 A：提供了会议时间 ─────────────────────────────────────────
        out_file_a = tmp_path / "user1" / "output" / "req1" / "actions.json"
        res_a = await extract_actions_agent(
            transcript="会议讨论实录...",
            meeting_start_time="2026-10-30 10:00:00",
            user_id="user1",
            request_id="req1",
            output_path=out_file_a,
            llm_client=mock_client,
        )

        assert res_a["code"] == 0
        assert res_a["message"] == "success"
        assert res_a["request_id"] == "req1"
        assert "actions" in res_a
        assert "actions_update" in res_a
        assert len(res_a["actions"]) == 2
        assert len(res_a["actions_update"]) == 2
        # 原文通道产出的待办均标记 origin="ai"
        assert all(act["origin"] == "ai" for act in res_a["actions"])

        # 原始 actions 字段保留原话
        assert res_a["actions"][0]["deadline"] == "明天18:00"
        # actions_update 回填了绝对时间
        assert res_a["actions_update"][0]["deadline_display"] == "2026/10/31 18:00"
        assert res_a["actions_update"][0]["deadline"] == "2026-10-31T18:00:00+08:00"

        # 验证 data.text 返回平铺待办且 file_name 对齐
        assert res_a["data"]["file_name"] == "actions_update.json"
        assert isinstance(res_a["data"]["text"], list)
        assert res_a["data"]["text"] == res_a["actions_update"]

        # 验证落盘文件：actions.json 与 actions_update.json 均为纯平铺数组
        assert out_file_a.is_file()
        disk_data_a = json.loads(out_file_a.read_text(encoding="utf-8"))
        assert isinstance(disk_data_a, list)
        assert len(disk_data_a) == 2

        out_file_update_a = out_file_a.parent / "actions_update.json"
        assert out_file_update_a.is_file()
        disk_update_a = json.loads(out_file_update_a.read_text(encoding="utf-8"))
        assert isinstance(disk_update_a, list)
        assert len(disk_update_a) == 2
        assert disk_update_a[0]["deadline_display"] == "2026/10/31 18:00"

        # ── 2. 态 B：未提供会议时间（完全跳过 Calendar） ──────────────────
        out_file_b = tmp_path / "user2" / "output" / "req2" / "actions.json"
        res_b = await extract_actions_agent(
            transcript="会议讨论实录...",
            meeting_start_time="",  # 空串
            extra={},
            user_id="user2",
            request_id="req2",
            output_path=out_file_b,
            llm_client=mock_client,
        )

        assert res_b["code"] == 0
        assert res_b["message"] == "success"
        assert res_b["request_id"] == "req2"
        assert "actions" in res_b
        assert "actions_update" not in res_b
        assert res_b["monitor"]["calendar_executed"] is False
        assert len(res_b["actions"]) == 2
        assert all(act["origin"] == "ai" for act in res_b["actions"])

        # 验证 data.text 返回平铺待办且 file_name 对齐
        assert res_b["data"]["file_name"] == "actions.json"
        assert isinstance(res_b["data"]["text"], list)
        assert res_b["data"]["text"] == res_b["actions"]

        # 验证落盘文件：仅生成 actions.json 纯平铺数组，不生成 actions_update.json
        assert out_file_b.is_file()
        disk_data_b = json.loads(out_file_b.read_text(encoding="utf-8"))
        assert isinstance(disk_data_b, list)
        assert len(disk_data_b) == 2

        out_file_update_b = out_file_b.parent / "actions_update.json"
        assert not out_file_update_b.is_file()

    asyncio.run(_test())


def test_extract_actions_agent_invalid_time_raises(tmp_path: Path):
    """严格 time 契约：非法 meeting_start_time / extra.time 必须在调用 LLM 前抛
    MeetingTimeFormatError，不再静默降级为态 B。"""
    mock_client = MagicMock()
    mock_client.chat_json = AsyncMock(return_value={"actions": []})

    async def _test():
        # 1) meeting_start_time 非法（斜杠日期）
        with pytest.raises(MeetingTimeFormatError):
            await extract_actions_agent(
                transcript="会议讨论实录...",
                meeting_start_time="2026/11/13 14:00",
                user_id="user_bad_a",
                request_id="req_bad_a",
                output_path=tmp_path / "bad_a" / "actions.json",
                llm_client=mock_client,
            )

        # 2) meeting_start_time 非法（形态合法但日期不存在）
        with pytest.raises(MeetingTimeFormatError):
            await extract_actions_agent(
                transcript="会议讨论实录...",
                meeting_start_time="2026-02-30 10:00",
                user_id="user_bad_b",
                request_id="req_bad_b",
                output_path=tmp_path / "bad_b" / "actions.json",
                llm_client=mock_client,
            )

        # 3) extra.time 非法（未传 meeting_start_time，回落到 extra.time）
        with pytest.raises(MeetingTimeFormatError):
            await extract_actions_agent(
                transcript="会议讨论实录...",
                extra={"time": "2026-11-13"},
                user_id="user_bad_c",
                request_id="req_bad_c",
                output_path=tmp_path / "bad_c" / "actions.json",
                llm_client=mock_client,
            )

        # 非法时间应在 LLM 调用前被拦截
        mock_client.chat_json.assert_not_called()

    asyncio.run(_test())


def test_extract_actions_agent_empty_time_still_state_b(tmp_path: Path):
    """空 / 纯空白 time 仍走态 B：跳过 Calendar，不产生 actions_update。"""
    mock_client = MagicMock()
    mock_client.chat_json = AsyncMock(
        return_value={
            "actions": [
                {
                    "title": "方案编写",
                    "item": "梳理总体技术架构设计方案",
                    "owner": "王五",
                    "deadline": "下周五",
                }
            ]
        }
    )

    async def _test():
        for idx, kwargs in enumerate(
            [
                {"meeting_start_time": "", "extra": {}},
                {"meeting_start_time": "   ", "extra": {}},
                {"meeting_start_time": "", "extra": {"time": "   "}},
            ]
        ):
            res = await extract_actions_agent(
                transcript="会议讨论实录...",
                user_id=f"user_empty_{idx}",
                request_id=f"req_empty_{idx}",
                output_path=tmp_path / f"empty_{idx}" / "actions.json",
                llm_client=mock_client,
                **kwargs,
            )
            assert res["monitor"]["calendar_executed"] is False
            assert "actions_update" not in res
            assert res["data"]["file_name"] == "actions.json"
            assert len(res["actions"]) == 1

    asyncio.run(_test())


def test_extract_actions_agent_rejects_non_list_actions_text(tmp_path: Path):
    """严格类型契约：texts['actions_text'] 存在但不是 list -> 在调用 LLM 前抛 ValueError。"""
    mock_client = MagicMock()
    mock_client.chat_json = AsyncMock(return_value={"actions": []})

    async def _test():
        with pytest.raises(ValueError, match="actions_text 必须是非空字符串组成的数组"):
            await extract_actions_agent(
                transcript="会议讨论实录...",
                texts={"actions_text": "not-a-list"},
                user_id="user_bad_text",
                request_id="req_bad_text",
                output_path=tmp_path / "bad_text" / "actions.json",
                llm_client=mock_client,
            )

        # 类型校验发生在 LLM 调用之前
        mock_client.chat_json.assert_not_called()

    asyncio.run(_test())


# ── 阶段五：双通道（用户通道 + 原文通道）编排层单测 ──────────────────────────

_USER_MARKER = "用户标记待办结构化专家"
_AI_MARKER = "会议待办事项提取专家"


def _make_dual_channel_client(
    *,
    ai_response=None,
    user_response=None,
    ai_error=None,
    user_error=None,
):
    """构造能按 system_prompt 区分两个通道的 mock LLM 客户端。

    返回 (client, calls)，calls 记录每个通道被调用次数，便于验证重试行为。
    """
    calls = {"ai": 0, "user": 0}

    async def _chat_json(*args, **kwargs):
        system_prompt = kwargs.get("system_prompt", "") or ""
        if _USER_MARKER in system_prompt:
            calls["user"] += 1
            if user_error is not None:
                raise user_error
            return user_response
        if _AI_MARKER in system_prompt:
            calls["ai"] += 1
            if ai_error is not None:
                raise ai_error
            return ai_response
        raise AssertionError(f"unexpected system_prompt: {system_prompt[:40]!r}")

    mock_client = MagicMock()
    mock_client.chat_json = AsyncMock(side_effect=_chat_json)
    return mock_client, calls


def _action(
    item: str,
    *,
    title: str | None = None,
    owner=None,
    deadline=None,
    collaborators=None,
    acceptance_criteria=None,
    dependency=None,
):
    return {
        "title": title if title is not None else item[:12],
        "item": item,
        "owner": owner,
        "deadline": deadline,
        "collaborators": collaborators or [],
        "acceptance_criteria": acceptance_criteria,
        "dependency": dependency,
    }


def test_extract_actions_agent_dual_channel_merges_duplicate(tmp_path: Path):
    """双通道成功：用户条目与 AI 条目重复时合并为一条，origin=user，AI 补缺；AI-only 保留 origin=ai。"""
    user_resp = {
        "actions": [_action("提交测试报告", owner=None, deadline=None)],
    }
    ai_resp = {
        "actions": [
            _action(
                "提交测试报告",
                owner="张三",
                deadline="下周五",
                acceptance_criteria="通过评审",
                collaborators=["李四"],
            ),
            _action("准备预发环境", owner="李四"),
        ],
    }
    client, calls = _make_dual_channel_client(ai_response=ai_resp, user_response=user_resp)

    async def _test():
        res = await extract_actions_agent(
            transcript="会议原文...",
            texts={"actions_text": ["提交测试报告"]},
            user_id="u_dual_merge",
            request_id="r_dual_merge",
            output_path=tmp_path / "dual_merge" / "actions.json",
            llm_client=client,
        )
        assert len(res["actions"]) == 2
        merged = res["actions"][0]
        assert merged["origin"] == "user"
        assert merged["item"] == "提交测试报告"
        assert merged["owner"] == "张三"
        assert merged["deadline"] == "下周五"
        assert merged["acceptance_criteria"] == "通过评审"
        assert merged["collaborators"] == ["李四"]

        ai_only = res["actions"][1]
        assert ai_only["origin"] == "ai"
        assert ai_only["item"] == "准备预发环境"

        # 两通道各成功一次，无重试
        assert calls == {"ai": 1, "user": 1}

    asyncio.run(_test())


def test_extract_actions_agent_monitor_counts(tmp_path: Path):
    """monitor 六项计数：user_input / user_output / ai_output / merged / dropped / fallback。"""
    user_resp = {"actions": [_action("提交测试报告")]}
    ai_resp = {
        "actions": [
            _action("提交测试报告", owner="张三", deadline="下周五"),
            _action("准备预发环境", owner="李四"),
        ],
    }
    client, _ = _make_dual_channel_client(ai_response=ai_resp, user_response=user_resp)

    async def _test():
        res = await extract_actions_agent(
            transcript="会议原文...",
            texts={"actions_text": ["提交测试报告"]},
            user_id="u_monitor",
            request_id="r_monitor",
            output_path=tmp_path / "monitor" / "actions.json",
            llm_client=client,
        )
        monitor = res["monitor"]
        assert monitor["user_input_count"] == 1
        assert monitor["user_output_count"] == 1
        assert monitor["ai_output_count"] == 1
        assert monitor["merged_count"] == 1
        assert monitor["dropped_count"] == 0
        assert monitor["user_fallback_count"] == 0
        assert monitor["total_count"] == 2

    asyncio.run(_test())


def test_extract_actions_agent_empty_actions_text_only_ai_channel(tmp_path: Path):
    """actions_text 为空：只调用原文通道，输出全部 origin=ai。"""
    ai_resp = {"actions": [_action("准备预发环境", owner="李四")]}
    client, calls = _make_dual_channel_client(ai_response=ai_resp)

    async def _test():
        res = await extract_actions_agent(
            transcript="会议原文...",
            texts={"actions_text": []},
            user_id="u_ai_only",
            request_id="r_ai_only",
            output_path=tmp_path / "ai_only" / "actions.json",
            llm_client=client,
        )
        assert calls == {"ai": 1, "user": 0}
        assert len(res["actions"]) == 1
        assert all(act["origin"] == "ai" for act in res["actions"])
        monitor = res["monitor"]
        assert monitor["user_input_count"] == 0
        assert monitor["user_output_count"] == 0
        assert monitor["ai_output_count"] == 1
        assert monitor["merged_count"] == 0
        assert monitor["user_fallback_count"] == 0

    asyncio.run(_test())


def test_extract_actions_agent_user_channel_failure_fallback(tmp_path: Path):
    """用户通道失败（重试后仍失败）：每条输入生成兜底 user 条目，AI 条目仍输出，fallback 计数正确。"""
    ai_resp = {"actions": [_action("组织核心链路压测", owner="张三")]}
    client, calls = _make_dual_channel_client(
        ai_response=ai_resp, user_error=RuntimeError("user channel down")
    )
    inputs = ["提交测试报告", "准备预发环境"]

    async def _test():
        res = await extract_actions_agent(
            transcript="会议原文...",
            texts={"actions_text": inputs},
            user_id="u_user_fail",
            request_id="r_user_fail",
            output_path=tmp_path / "user_fail" / "actions.json",
            llm_client=client,
        )
        # 用户通道重试一次 -> 共 2 次调用；原文通道成功 1 次
        assert calls == {"ai": 1, "user": 2}

        user_entries = [a for a in res["actions"] if a["origin"] == "user"]
        ai_entries = [a for a in res["actions"] if a["origin"] == "ai"]
        assert len(user_entries) == 2
        assert [a["item"] for a in user_entries] == inputs
        assert all(a["owner"] is None for a in user_entries)
        assert len(ai_entries) == 1
        assert ai_entries[0]["item"] == "组织核心链路压测"

        monitor = res["monitor"]
        assert monitor["user_fallback_count"] == 2
        assert monitor["user_output_count"] == 2
        assert monitor["ai_output_count"] == 1
        assert monitor["dropped_count"] == 0

    asyncio.run(_test())


def test_extract_actions_agent_ai_channel_failure_keeps_user(tmp_path: Path):
    """原文通道失败（重试后仍失败）：用户条目仍输出，ai_output_count=0。"""
    user_resp = {"actions": [_action("提交测试报告")]}
    client, calls = _make_dual_channel_client(
        user_response=user_resp, ai_error=RuntimeError("ai channel down")
    )

    async def _test():
        res = await extract_actions_agent(
            transcript="会议原文...",
            texts={"actions_text": ["提交测试报告"]},
            user_id="u_ai_fail",
            request_id="r_ai_fail",
            output_path=tmp_path / "ai_fail" / "actions.json",
            llm_client=client,
        )
        # 原文通道重试一次 -> 共 2 次调用；用户通道成功 1 次
        assert calls == {"ai": 2, "user": 1}
        assert len(res["actions"]) == 1
        assert res["actions"][0]["origin"] == "user"
        assert res["actions"][0]["item"] == "提交测试报告"
        assert res["monitor"]["ai_output_count"] == 0
        assert res["monitor"]["user_output_count"] == 1
        assert res["monitor"]["user_fallback_count"] == 0

    asyncio.run(_test())


def test_extract_actions_agent_both_channels_failure_no_raise(tmp_path: Path):
    """两个通道都失败：用户条目兜底输出，不抛异常，AI 输出为 0。"""
    client, calls = _make_dual_channel_client(
        ai_error=RuntimeError("ai down"), user_error=RuntimeError("user down")
    )
    inputs = ["提交测试报告", "准备预发环境"]

    async def _test():
        res = await extract_actions_agent(
            transcript="会议原文...",
            texts={"actions_text": inputs},
            user_id="u_both_fail",
            request_id="r_both_fail",
            output_path=tmp_path / "both_fail" / "actions.json",
            llm_client=client,
        )
        assert calls == {"ai": 2, "user": 2}
        assert len(res["actions"]) == 2
        assert all(a["origin"] == "user" for a in res["actions"])
        assert [a["item"] for a in res["actions"]] == inputs
        monitor = res["monitor"]
        assert monitor["user_fallback_count"] == 2
        assert monitor["ai_output_count"] == 0
        assert monitor["user_output_count"] == 2

    asyncio.run(_test())


def test_extract_actions_agent_coverage_dropped_logged(tmp_path: Path, caplog):
    """覆盖校验：用户通道输出未覆盖某条输入 -> dropped_count>0 且记录 [ACTIONS:USER:DROPPED]。"""
    caplog.set_level(logging.INFO, logger="tasks.actions.agent")
    inputs = ["提交测试报告", "核对年度财务报表数据"]
    # 用户通道只覆盖第一条，第二条被丢弃
    user_resp = {"actions": [_action("提交测试报告")]}
    client, _ = _make_dual_channel_client(ai_response={"actions": []}, user_response=user_resp)

    async def _test():
        res = await extract_actions_agent(
            transcript="会议原文...",
            texts={"actions_text": inputs},
            user_id="u_dropped",
            request_id="r_dropped",
            output_path=tmp_path / "dropped" / "actions.json",
            llm_client=client,
        )
        assert res["monitor"]["dropped_count"] == 1
        assert len(res["actions"]) == 1
        assert res["actions"][0]["origin"] == "user"

    asyncio.run(_test())

    dropped_logs = [
        record.getMessage()
        for record in caplog.records
        if "[ACTIONS:USER:DROPPED]" in record.getMessage()
    ]
    assert len(dropped_logs) == 1
    assert "核对年度财务报表数据" in dropped_logs[0]


def test_extract_actions_agent_state_a_actions_update_origin(tmp_path: Path):
    """态 A：存在 actions_update，deadline 带 +08:00，origin 保留。"""
    user_resp = {"actions": [_action("提交测试报告", owner=None, deadline=None)]}
    ai_resp = {
        "actions": [
            _action("提交测试报告", owner="张三", deadline="明天18:00"),
            _action("准备预发环境", owner="李四", deadline="下周五"),
        ]
    }
    client, _ = _make_dual_channel_client(ai_response=ai_resp, user_response=user_resp)

    async def _test():
        res = await extract_actions_agent(
            transcript="会议原文...",
            meeting_start_time="2026-10-30 10:00:00",
            texts={"actions_text": ["提交测试报告"]},
            user_id="u_state_a",
            request_id="r_state_a",
            output_path=tmp_path / "state_a" / "actions.json",
            llm_client=client,
        )
        assert "actions_update" in res
        updates = res["actions_update"]
        assert len(updates) == 2

        assert updates[0]["origin"] == "user"
        assert updates[0]["deadline"] == "2026-10-31T18:00:00+08:00"
        assert updates[0]["deadline"].endswith("+08:00")

        assert updates[1]["origin"] == "ai"
        assert updates[1]["deadline"] == "2026-11-06T18:00:00+08:00"
        assert updates[1]["deadline"].endswith("+08:00")

    asyncio.run(_test())


def test_extract_actions_agent_state_b_eight_fields(tmp_path: Path):
    """态 B：无 actions_update，条目保持标准 8 字段。"""
    ai_resp = {"actions": [_action("准备预发环境", owner="李四", deadline="下周五")]}
    client, _ = _make_dual_channel_client(ai_response=ai_resp)

    async def _test():
        res = await extract_actions_agent(
            transcript="会议原文...",
            texts={},
            user_id="u_state_b",
            request_id="r_state_b",
            output_path=tmp_path / "state_b" / "actions.json",
            llm_client=client,
        )
        assert "actions_update" not in res
        assert len(res["actions"]) == 1
        assert set(res["actions"][0].keys()) == set(STANDARD_ACTION_FIELDS)
        assert res["actions"][0]["origin"] == "ai"

    asyncio.run(_test())



def test_build_user_actions_message_adaptive_context():
    """短会议直通全文；长会议按前600字/后300字沿句边界切片且不超5000字；空原文不附带参考。"""
    from tasks.actions.agent import (
        FULL_CONTEXT_MAX_CHARS,
        LOCAL_CONTEXT_MAX_CHARS,
        build_user_actions_message,
    )

    # 1. 空原文
    msg_empty = build_user_actions_message(["把压测报告发一下"], transcript="   ")
    assert "【用户标记待办原文】" in msg_empty
    assert "【会议原文参考】" not in msg_empty

    # 2. 短会议直通全文
    short_transcript = "张三：今天讨论支付重构。\n李四：我周五前把压测报告发一下。"
    msg_short = build_user_actions_message(["把压测报告发一下"], transcript=short_transcript)
    assert "【会议原文参考】" in msg_short
    assert short_transcript in msg_short

    # 3. 长会议局部切片（> 5000 字）
    filler_lines = [f"第{i:03d}句：这是一段很长的背景讨论用于填充会议长度，确保超过五千字阈值。" for i in range(180)]
    target_idx = 90
    filler_lines[target_idx - 2] = "李四：关于支付网关压测，大家确认一下谁来发报告。"
    filler_lines[target_idx] = "王五：我这周五下班前把支付压测报告发群里。"
    filler_lines[target_idx + 1] = "张三：好的，赵六配合提供测试数据。"
    long_transcript = "\n".join(filler_lines)
    assert len(long_transcript) > FULL_CONTEXT_MAX_CHARS

    msg_long = build_user_actions_message(["把支付压测报告发群里"], transcript=long_transcript)
    assert "【会议原文参考】" in msg_long
    ref_part = msg_long.split("【会议原文参考】\n", 1)[1]
    assert len(ref_part) <= LOCAL_CONTEXT_MAX_CHARS
    assert "李四：关于支付网关压测" in ref_part
    assert "王五：我这周五下班前把支付压测报告发群里" in ref_part
    assert "张三：好的，赵六配合提供测试数据" in ref_part


def test_extract_actions_agent_empty_transcript_raises(tmp_path: Path):
    """transcript 为空时必须在调用 LLM 前直接报错。"""
    client, calls = _make_dual_channel_client()

    async def _test():
        with pytest.raises(ValueError, match="transcript 不能为空"):
            await extract_actions_agent(
                transcript="   ",
                texts={"actions_text": ["提交测试报告"]},
                output_path=tmp_path / "empty_tr" / "actions.json",
                llm_client=client,
            )
        assert calls == {"ai": 0, "user": 0}

    asyncio.run(_test())


def test_merge_user_ai_relaxed_owner_deadline_and_field_fusion():
    """merge_user_ai 支持 owner 包含/拆分兼容、deadline 包含取更精确、title 匹配、acc/dep 拼接。"""
    from tasks.actions.merge import merge_user_ai

    user_actions = [
        _action(
            "把接口联调文档发给王五看下",
            title="发送接口联调文档",
            owner="张三",
            deadline="周五",
            collaborators=["王五"],
            acceptance_criteria="王五确认",
            dependency="接口冻结",
        )
    ]
    ai_actions = [
        _action(
            "张三完成接口联调文档输出并同步评审",
            title="发送接口联调文档",
            owner="张三、李四",
            deadline="本周五下班前",
            collaborators=["李四"],
            acceptance_criteria="补充压测数据",
            dependency="接口冻结并发布",
        )
    ]

    merged = merge_user_ai(user_actions, ai_actions)
    assert len(merged) == 1
    item = merged[0]
    assert item["origin"] == "user"
    assert item["title"] == "发送接口联调文档"
    assert item["item"] == "把接口联调文档发给王五看下"
    assert item["owner"] == "张三、李四"
    assert item["deadline"] == "本周五下班前"
    assert item["collaborators"] == ["王五", "李四"]
    assert item["acceptance_criteria"] == "王五确认；补充压测数据"
    assert item["dependency"] == "接口冻结并发布"


def test_merge_user_ai_containment_length_guard():
    """短串长度 < 4 时不触发 containment 捷径，避免无 owner 短词误合并。"""
    from tasks.actions.merge import merge_user_ai

    user_actions = [_action("写报告", title="写报告", owner=None)]
    ai_actions = [_action("写报告财务", title="写报告财务", owner="李四")]

    merged = merge_user_ai(user_actions, ai_actions)
    assert len(merged) == 2
    assert [m["origin"] for m in merged] == ["user", "ai"]


def test_check_user_coverage_char_fallback():
    """代词消歧改写后，单字覆盖率 >= 0.60 仍判定为已覆盖。"""
    from tasks.actions.coverage import check_user_coverage

    res = check_user_coverage(
        ["把支付压测报告发群里"],
        [_action("发送支付压测报告至项目群", title="发送支付压测报告")],
    )
    assert res.covered == [0]
    assert res.dropped == []
