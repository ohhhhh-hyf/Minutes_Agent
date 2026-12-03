"""基于 LangGraph 的待办质量评测工作流。"""
from __future__ import annotations

import json
import re
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from langgraph.graph import END, START, StateGraph

from config import DeepSeekSettings, load_deepseek_settings
from prompts import JUDGE_SYSTEM_PROMPT, build_judge_user_prompt
from schemas import JudgeGraphState, JudgeResult, JudgeSample

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def _stringify_field(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return json.dumps(value, ensure_ascii=False, indent=2)


def _strip_json_fences(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = _CODE_FENCE_RE.sub("", cleaned).strip()
    return cleaned


def build_deepseek_llm(settings: DeepSeekSettings | None = None) -> ChatOpenAI:
    """构建 DeepSeek ChatOpenAI 客户端。"""
    cfg = settings or load_deepseek_settings()
    if not cfg.api_key:
        raise ValueError(
            "未配置 DEEPSEEK_API_KEY，请在 actions_judge/.env 中填入你的 DeepSeek API Key。"
        )
    return ChatOpenAI(
        api_key=cfg.api_key,
        base_url=cfg.base_url,
        model=cfg.model,
        temperature=cfg.temperature,
        max_tokens=cfg.max_tokens,
        model_kwargs={"response_format": {"type": "json_object"}},
    )


def build_judge_graph(llm: Any | None = None):
    """构建 LangGraph 评测图：prepare_input -> evaluate_with_llm -> parse_result。"""

    def prepare_input(state: JudgeGraphState) -> dict[str, Any]:
        transcript = _stringify_field(state.get("meeting_transcript"))
        if not transcript:
            return {"error": "meeting_transcript 不能为空"}
        return {
            "meeting_transcript": transcript,
            "user_ground_truth": _stringify_field(state.get("user_ground_truth")) or "（无）",
            "model_output_todo": _stringify_field(state.get("model_output_todo")) or "[]",
            "error": None,
        }

    def evaluate_with_llm(state: JudgeGraphState) -> dict[str, Any]:
        if state.get("error"):
            return {}
        client = llm or build_deepseek_llm()
        user_prompt = build_judge_user_prompt(
            meeting_transcript=state["meeting_transcript"],
            user_ground_truth=state["user_ground_truth"],
            model_output_todo=state["model_output_todo"],
        )
        response = client.invoke(
            [
                SystemMessage(content=JUDGE_SYSTEM_PROMPT),
                HumanMessage(content=user_prompt),
            ]
        )
        content = response.content if hasattr(response, "content") else str(response)
        return {"raw_llm_output": str(content)}

    def parse_result(state: JudgeGraphState) -> dict[str, Any]:
        if state.get("error"):
            return {}
        raw = _strip_json_fences(state.get("raw_llm_output") or "")
        try:
            data = json.loads(raw)
            parsed = JudgeResult.model_validate(data)
            return {"result": parsed.model_dump(), "error": None}
        except Exception as exc:
            return {"error": f"评测结果 JSON 解析失败: {exc}"}

    builder = StateGraph(JudgeGraphState)
    builder.add_node("prepare_input", prepare_input)
    builder.add_node("evaluate_with_llm", evaluate_with_llm)
    builder.add_node("parse_result", parse_result)

    builder.add_edge(START, "prepare_input")
    builder.add_edge("prepare_input", "evaluate_with_llm")
    builder.add_edge("evaluate_with_llm", "parse_result")
    builder.add_edge("parse_result", END)

    return builder.compile()


def run_judge_sample(sample: JudgeSample, compiled_graph: Any | None = None) -> dict[str, Any]:
    """执行单条待办样本评测。"""
    graph = compiled_graph or build_judge_graph()
    final_state = graph.invoke(
        {
            "sample_id": sample.sample_id,
            "meeting_transcript": sample.meeting_transcript,
            "user_ground_truth": _stringify_field(sample.user_ground_truth),
            "model_output_todo": _stringify_field(sample.model_output_todo),
        }
    )
    return {
        "sample_id": sample.sample_id,
        "result": final_state.get("result"),
        "error": final_state.get("error"),
    }
