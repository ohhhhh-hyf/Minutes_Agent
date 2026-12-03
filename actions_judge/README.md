# actions_judge（独立待办质量评测项目）

基于 **LangGraph + DeepSeek** 的会议待办质量自动评分工具。

## 目录结构

- `.env`：填入 `DEEPSEEK_API_KEY`（已预留配置项）
- `prompts.py`：纯结果导向待办评测 Prompt（聚焦不漏、不重/同类合并、不乱提、事实准）
- `schemas.py`：输入样本 `JudgeSample`、评测结果 `JudgeResult` 与 LangGraph 状态定义
- `data_loader.py`：Excel 读取接口（预留 `meeting_transcript`、`user_ground_truth`、`model_output_todo` 三列）与占位模板
- `graph.py`：LangGraph 状态机（`prepare_input -> evaluate_with_llm -> parse_result`）
- `main.py`：命令行运行入口

## 快速使用

1. 在 `actions_judge/.env` 中填入你的 DeepSeek Key：
   ```env
   DEEPSEEK_API_KEY=sk-xxxxxxxx
   ```
2. 准备 Excel（表头包含 `meeting_transcript`、`user_ground_truth`、`model_output_todo`，可选 `sample_id`）：
   ```bash
   python main.py --excel ./eval_data.xlsx --output ./eval_results.json
   ```
   （可在 `data_loader.py` 的 `DEFAULT_COLUMN_MAP` 中按实际 Excel 表头修改列名映射。）
