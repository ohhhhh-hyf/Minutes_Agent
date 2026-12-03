"""阶段 4：用户待办 vs 原文 AI 待办保守去重（tasks.actions.merge）单元测试。

覆盖点：
- 精确匹配与字段合并（origin=user，AI 补缺）；
- owner / deadline 硬门控；
- containment 包含关系匹配；
- 模糊阈值匹配与低分不合并；
- 灰度区间只记日志不合并；
- 用户优先与 collaborators 并集去重；
- 输出顺序（用户在前、AI-only 在后）；
- 空输入；
- match_threshold 参数注入；
- 启动阈值环境变量非法/越界回落。
"""
import importlib
import logging

import pytest

from tasks.actions import merge as merge_module
from tasks.actions.merge import (
    DEFAULT_MATCH_THRESHOLD,
    MATCH_THRESHOLD_ENV,
    merge_user_ai,
)


def test_merge_exact_match_origin_user_and_ai_fill():
    """精确匹配：合并为一条，origin=user，item/title 保留用户，owner/deadline/acceptance 由 AI 补缺。"""
    user_actions = [{"item": "提交测试报告", "title": "提交测试报告"}]
    ai_actions = [
        {
            "item": "提交测试报告",
            "title": "提交测试报告",
            "owner": "张三",
            "deadline": "下周五",
            "acceptance_criteria": "测试通过率 100%",
            "collaborators": ["李四"],
        }
    ]

    result = merge_user_ai(user_actions, ai_actions)

    assert len(result) == 1
    merged = result[0]
    assert merged["origin"] == "user"
    assert merged["item"] == "提交测试报告"
    assert merged["title"] == "提交测试报告"
    # AI 补缺字段
    assert merged["owner"] == "张三"
    assert merged["deadline"] == "下周五"
    assert merged["acceptance_criteria"] == "测试通过率 100%"
    assert merged["collaborators"] == ["李四"]


def test_merge_owner_conflict_keeps_both():
    """owner 硬门控：张三 vs 李四 -> 不合并，两条都保留。"""
    user_actions = [{"item": "提交测试报告", "owner": "张三"}]
    ai_actions = [{"item": "提交测试报告", "owner": "李四"}]

    result = merge_user_ai(user_actions, ai_actions)

    assert len(result) == 2
    assert result[0]["origin"] == "user"
    assert result[0]["owner"] == "张三"
    assert result[1]["origin"] == "ai"
    assert result[1]["owner"] == "李四"


def test_merge_deadline_conflict_keeps_both():
    """deadline 硬门控：下周三 vs 下周五 -> 不合并，两条都保留。"""
    user_actions = [{"item": "提交测试报告", "deadline": "下周三"}]
    ai_actions = [{"item": "提交测试报告", "deadline": "下周五"}]

    result = merge_user_ai(user_actions, ai_actions)

    assert len(result) == 2
    assert result[0]["origin"] == "user"
    assert result[0]["deadline"] == "下周三"
    assert result[1]["origin"] == "ai"
    assert result[1]["deadline"] == "下周五"


def test_merge_containment_ratio_merges():
    """包含关系且长度比 >= 0.60 -> 合并（短句被长句包含）。"""
    user_actions = [{"item": "提交测试报告"}]
    ai_actions = [{"item": "提交测试报告给老王"}]

    result = merge_user_ai(user_actions, ai_actions)

    assert len(result) == 1
    assert result[0]["origin"] == "user"
    assert result[0]["item"] == "提交测试报告"


def test_merge_fuzzy_threshold_merges():
    """模糊相似度达到阈值 -> 合并。"""
    user_actions = [{"item": "准备预发环境"}]
    ai_actions = [{"item": "准备预发测试环境"}]

    result = merge_user_ai(user_actions, ai_actions)

    assert len(result) == 1
    assert result[0]["origin"] == "user"
    assert result[0]["item"] == "准备预发环境"


def test_merge_low_score_keeps_both():
    """低相似度（< REVIEW_THRESHOLD）-> 不合并。"""
    user_actions = [{"item": "整理测试文档"}]
    ai_actions = [{"item": "整理测试报告"}]

    result = merge_user_ai(user_actions, ai_actions)

    assert len(result) == 2
    assert result[0]["origin"] == "user"
    assert result[0]["item"] == "整理测试文档"
    assert result[1]["origin"] == "ai"
    assert result[1]["item"] == "整理测试报告"


def test_merge_gray_zone_logs_and_keeps_both(caplog):
    """灰度区间（REVIEW_THRESHOLD <= score < 阈值）-> 只记 GRAY 日志，不合并。"""
    caplog.set_level(logging.INFO, logger="agentflow")
    user_actions = [{"item": "提交测试报告"}]
    ai_actions = [{"item": "提交报告"}]

    result = merge_user_ai(user_actions, ai_actions)

    assert len(result) == 2
    assert result[0]["origin"] == "user"
    assert result[1]["origin"] == "ai"
    gray_records = [
        record for record in caplog.records if "ACTIONS:DEDUPE:GRAY" in record.getMessage()
    ]
    assert len(gray_records) == 1
    assert "score=" in gray_records[0].getMessage()


def test_merge_user_priority_and_collaborators_union():
    """用户优先：item/title 保留用户；owner/deadline 用户有值则保留；collaborators 并集去重。"""
    user_actions = [
        {
            "item": "提交测试报告",
            "title": "用户标题",
            "owner": "张三",
            "deadline": "下周三",
            "acceptance_criteria": "用户验收",
            "dependency": "用户依赖",
            "collaborators": ["李四", "王五"],
        }
    ]
    ai_actions = [
        {
            "item": "提交测试报告",
            "title": "AI 标题",
            "owner": "张三",
            "deadline": "下周三",
            "acceptance_criteria": "AI 验收",
            "dependency": "AI 依赖",
            "collaborators": ["王五", "赵六"],
        }
    ]

    result = merge_user_ai(user_actions, ai_actions)

    assert len(result) == 1
    merged = result[0]
    assert merged["origin"] == "user"
    assert merged["item"] == "提交测试报告"
    assert merged["title"] == "用户标题"
    assert merged["owner"] == "张三"
    assert merged["deadline"] == "下周三"
    assert merged["acceptance_criteria"] == "用户验收；AI 验收"
    assert merged["dependency"] == "用户依赖；AI 依赖"
    # 并集去重，用户项在前
    assert merged["collaborators"] == ["李四", "王五", "赵六"]


def test_merge_output_order_user_first_then_ai_only():
    """输出顺序：用户条目在前，未匹配 AI 条目在后。"""
    user_actions = [{"item": "提交测试报告", "owner": "张三"}]
    ai_actions = [
        {"item": "提交测试报告", "owner": "张三"},
        {"item": "准备预发环境", "owner": "李四"},
    ]

    result = merge_user_ai(user_actions, ai_actions)

    assert len(result) == 2
    assert result[0]["origin"] == "user"
    assert result[0]["item"] == "提交测试报告"
    assert result[1]["origin"] == "ai"
    assert result[1]["item"] == "准备预发环境"


def test_merge_empty_inputs():
    """空输入：user 为空 -> AI 全量 origin=ai；ai 为空 -> user 全量 origin=user；双空 -> []。"""
    ai_only = merge_user_ai([], [{"item": "准备预发环境", "owner": "李四"}])
    assert len(ai_only) == 1
    assert ai_only[0]["origin"] == "ai"
    assert ai_only[0]["item"] == "准备预发环境"

    user_only = merge_user_ai([{"item": "提交测试报告", "owner": "张三"}], [])
    assert len(user_only) == 1
    assert user_only[0]["origin"] == "user"
    assert user_only[0]["item"] == "提交测试报告"

    assert merge_user_ai([], []) == []


def test_merge_match_threshold_injection_blocks_fuzzy():
    """match_threshold 注入：0.99 时模糊项（score≈0.857）不合并。"""
    user_actions = [{"item": "准备预发环境"}]
    ai_actions = [{"item": "准备预发测试环境"}]

    result = merge_user_ai(user_actions, ai_actions, match_threshold=0.99)

    assert len(result) == 2
    assert result[0]["origin"] == "user"
    assert result[1]["origin"] == "ai"


@pytest.mark.parametrize("raw_value", ["not-a-number", "1.5", "-0.1"])
def test_match_threshold_env_invalid_falls_back(monkeypatch, raw_value):
    """启动阈值环境变量非法/越界 -> 回落 DEFAULT_MATCH_THRESHOLD。"""
    monkeypatch.setenv(MATCH_THRESHOLD_ENV, raw_value)
    importlib.reload(merge_module)
    try:
        assert merge_module.MATCH_THRESHOLD == merge_module.DEFAULT_MATCH_THRESHOLD
        assert merge_module.DEFAULT_MATCH_THRESHOLD == DEFAULT_MATCH_THRESHOLD
    finally:
        monkeypatch.delenv(MATCH_THRESHOLD_ENV, raising=False)
        importlib.reload(merge_module)


def test_match_threshold_env_valid_applied(monkeypatch):
    """启动阈值环境变量合法 -> 生效。"""
    monkeypatch.setenv(MATCH_THRESHOLD_ENV, "0.60")
    importlib.reload(merge_module)
    try:
        assert merge_module.MATCH_THRESHOLD == 0.60
    finally:
        monkeypatch.delenv(MATCH_THRESHOLD_ENV, raising=False)
        importlib.reload(merge_module)



def test_merge_user_ai_async_semantic_pairing_and_field_fusion():
    """语义不同字面但同一待办时，轻量 LLM 下标配对成功并走确定性字段融合。"""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from tasks.actions.dedupe import merge_user_ai_async

    user_actions = [
        {
            "title": "跟进老王报价",
            "item": "找老王确认下那边的报价单",
            "owner": "张三",
            "deadline": "周五",
            "collaborators": ["王五"],
            "acceptance_criteria": None,
            "dependency": None,
        }
    ]
    ai_actions = [
        {
            "title": "完成商务报价审批",
            "item": "推进客户商务报价审批并回传合同",
            "owner": "张三、李四",
            "deadline": "本周五下班前",
            "collaborators": ["李四"],
            "acceptance_criteria": "审批通过",
            "dependency": "法务审核",
        }
    ]

    mock_client = MagicMock()
    mock_client.chat_json = AsyncMock(return_value={"pairs": [[0, 0]]})

    result = asyncio.run(merge_user_ai_async(user_actions, ai_actions, llm_client=mock_client))
    assert len(result) == 1
    assert result[0]["origin"] == "user"
    assert result[0]["title"] == "跟进老王报价"
    assert result[0]["owner"] == "张三、李四"
    assert result[0]["deadline"] == "本周五下班前"
    assert result[0]["collaborators"] == ["王五", "李四"]
    assert result[0]["acceptance_criteria"] == "审批通过"
    assert result[0]["dependency"] == "法务审核"
    mock_client.chat_json.assert_awaited_once()


def test_merge_user_ai_async_skips_llm_when_stage1_exhausted():
    """Stage 1 精确匹配已消耗完任一侧剩余条目时，跳过 LLM 调用（0 次调用）。"""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from tasks.actions.dedupe import merge_user_ai_async

    mock_client = MagicMock()
    mock_client.chat_json = AsyncMock(return_value={"pairs": []})

    result = asyncio.run(
        merge_user_ai_async(
            [{"title": "提交测试报告", "item": "提交测试报告", "owner": "张三"}],
            [
                {"title": "提交测试报告", "item": "提交测试报告", "owner": "张三"},
                {"title": "准备预发环境", "item": "准备预发环境", "owner": "李四"},
            ],
            llm_client=mock_client,
        )
    )
    assert len(result) == 2
    mock_client.chat_json.assert_not_called()


def test_merge_user_ai_async_rejects_invalid_and_conflicting_pairs():
    """Python 确定性校验拦截越界下标、布尔值、重复下标及 owner/deadline 冲突配对。"""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from tasks.actions.dedupe import merge_user_ai_async

    user_actions = [
        {"title": "任务A", "item": "任务A", "owner": "张三", "deadline": "周三"},
        {"title": "任务B", "item": "任务B", "owner": "张三", "deadline": "周三"},
    ]
    ai_actions = [
        {"title": "AI任务1", "item": "AI任务1", "owner": "李四", "deadline": "周三"},
        {"title": "AI任务2", "item": "AI任务2", "owner": "张三", "deadline": "周五"},
        {"title": "AI任务3", "item": "AI任务3", "owner": "张三", "deadline": "周三"},
    ]

    mock_client = MagicMock()
    mock_client.chat_json = AsyncMock(
        return_value={
            "pairs": [
                [0, 0],       # owner 冲突
                [0, 1],       # deadline 冲突
                [99, 0],      # 越界
                [True, 2],    # 布尔值非法
                [1, 2],       # 合法
                [1, 2],       # 重复下标
            ]
        }
    )

    result = asyncio.run(merge_user_ai_async(user_actions, ai_actions, llm_client=mock_client))
    # 仅 [1, 2] 合并成功，剩余 1 user + 2 ai + 1 merged = 4 条
    assert len(result) == 4
    assert [r["origin"] for r in result] == ["user", "user", "ai", "ai"]


def test_merge_user_ai_async_falls_back_to_fuzzy_on_llm_error():
    """LLM 配对异常时无感降级回 Stage 2 规则模糊匹配。"""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from tasks.actions.dedupe import merge_user_ai_async

    mock_client = MagicMock()
    mock_client.chat_json = AsyncMock(side_effect=RuntimeError("timeout"))

    result = asyncio.run(
        merge_user_ai_async(
            [{"title": "准备预发环境", "item": "准备预发环境", "owner": "李四"}],
            [{"title": "准备预发测试环境", "item": "准备预发测试环境", "owner": "李四"}],
            llm_client=mock_client,
        )
    )
    assert len(result) == 1
    assert result[0]["origin"] == "user"
