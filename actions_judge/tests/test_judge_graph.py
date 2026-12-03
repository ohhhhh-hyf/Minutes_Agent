"""actions_judge 独立项目单元测试。"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import openpyxl
import pytest

PROJECT_DIR = Path(__file__).resolve().parents[1]
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from config import DeepSeekSettings, load_deepseek_settings  # noqa: E402
from data_loader import get_placeholder_samples, load_samples_from_excel  # noqa: E402
from graph import build_deepseek_llm, build_judge_graph, run_judge_sample  # noqa: E402
from schemas import JudgeSample  # noqa: E402


class _MockLLM:
    def __init__(self, reply: str):
        self.reply = reply
        self.calls = 0

    def invoke(self, messages):
        self.calls += 1
        return SimpleNamespace(content=self.reply)


def test_load_deepseek_settings_and_missing_key_raises(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "DEEPSEEK_API_KEY=\nDEEPSEEK_BASE_URL=https://api.deepseek.com\nDEEPSEEK_MODEL=deepseek-chat\n",
        encoding="utf-8",
    )
    settings = load_deepseek_settings(env_file)
    assert isinstance(settings, DeepSeekSettings)
    assert settings.api_key == ""
    assert settings.base_url == "https://api.deepseek.com"
    assert settings.model == "deepseek-chat"

    with pytest.raises(ValueError, match="DEEPSEEK_API_KEY"):
        build_deepseek_llm(settings)


def test_run_judge_sample_success_with_fenced_json():
    mock_llm = _MockLLM(
        """```json
{
  "overall_score": 4.0,
  "error_analysis": [
    {
      "error_type": "轻微未合并/颗粒度过碎",
      "source": "输出结果",
      "description": "用户标注的两条补充内容未合并"
    }
  ]
}
```"""
    )
    graph = build_judge_graph(llm=mock_llm)
    sample = JudgeSample(
        sample_id="case_1",
        meeting_transcript="张三：周五前把压测报告发群里。",
        user_ground_truth=["周五前发压测报告"],
        model_output_todo=[{"title": "发送压测报告", "owner": "张三"}],
    )
    out = run_judge_sample(sample, compiled_graph=graph)
    assert out["error"] is None
    assert out["result"]["overall_score"] == 4.0
    assert len(out["result"]["error_analysis"]) == 1
    assert mock_llm.calls == 1


def test_run_judge_sample_empty_transcript_skips_llm():
    mock_llm = _MockLLM('{"overall_score": 5.0, "error_analysis": []}')
    graph = build_judge_graph(llm=mock_llm)
    sample = JudgeSample(
        sample_id="case_empty",
        meeting_transcript="   ",
        user_ground_truth=[],
        model_output_todo=[],
    )
    out = run_judge_sample(sample, compiled_graph=graph)
    assert out["result"] is None
    assert "meeting_transcript" in out["error"]
    assert mock_llm.calls == 0


def test_load_samples_from_excel(tmp_path: Path):
    xlsx_path = tmp_path / "eval.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["sample_id", "meeting_transcript", "user_ground_truth", "model_output_todo"])
    ws.append(["s1", "张三周五交报告", '["交报告"]', '[{"title":"交报告","owner":"张三"}]'])
    ws.append(["s2", "", "[]", "[]"])  # 空原文跳过
    wb.save(xlsx_path)

    samples = load_samples_from_excel(xlsx_path)
    assert len(samples) == 1
    assert samples[0].sample_id == "s1"
    assert samples[0].meeting_transcript == "张三周五交报告"


def test_placeholder_samples_ready():
    placeholders = get_placeholder_samples()
    assert len(placeholders) == 1
    assert placeholders[0].sample_id == "placeholder_1"
