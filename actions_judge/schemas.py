"""评测输入输出数据模型与 LangGraph 状态定义。"""
from __future__ import annotations

from typing import Any, TypedDict

from pydantic import BaseModel, Field


class JudgeSample(BaseModel):
    """单条待办评测样本（后续从 Excel 读取并映射为此结构）。"""

    sample_id: str = Field(default="sample_1", description="样本编号 / Excel 行标识")
    meeting_transcript: str = Field(..., description="会议原文")
    user_ground_truth: Any = Field(
        default="", description="用户标注待办原文（字符串或字符串数组）"
    )
    model_output_todo: Any = Field(
        ..., description="待测模型最终输出的待办列表（JSON 字符串或列表）"
    )


class ErrorItem(BaseModel):
    """单条错误分析记录。"""

    error_type: str = Field(..., description="错误类型")
    source: str = Field(..., description="问题来源：会议原文 / 用户标注 / 输出结果")
    description: str = Field(..., description="具体偏差描述")


class JudgeResult(BaseModel):
    """待办评测最终输出结构。"""

    overall_score: float = Field(..., ge=1.0, le=5.0, description="综合评分（1.0~5.0）")
    error_analysis: list[ErrorItem] = Field(
        default_factory=list, description="错误分析列表"
    )


class JudgeGraphState(TypedDict, total=False):
    """LangGraph 评测状态。"""

    sample_id: str
    meeting_transcript: str
    user_ground_truth: str
    model_output_todo: str
    raw_llm_output: str
    result: dict[str, Any]
    error: str | None
