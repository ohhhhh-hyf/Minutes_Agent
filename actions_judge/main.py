"""actions_judge 独立评测入口。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# 确保作为独立项目直接运行 `python main.py` 时可导入同目录模块
sys.path.insert(0, str(Path(__file__).resolve().parent))

from data_loader import get_placeholder_samples, load_samples_from_excel
from graph import build_judge_graph, run_judge_sample


def main() -> None:
    parser = argparse.ArgumentParser(description="基于 LangGraph 的待办质量批量评测工具")
    parser.add_argument("--excel", type=str, default="", help="输入 Excel 文件路径")
    parser.add_argument("--sheet", type=str, default=None, help="Excel Sheet 名称（默认活动页）")
    parser.add_argument("--output", type=str, default="", help="评测结果 JSON 输出路径")
    args = parser.parse_args()

    if args.excel:
        samples = load_samples_from_excel(args.excel, sheet_name=args.sheet)
    else:
        print("[INFO] 未指定 --excel，使用占位样本模板（请在 data_loader.py 或 Excel 中填入真实数据）。")
        samples = get_placeholder_samples()

    graph = build_judge_graph()
    results = [run_judge_sample(sample, compiled_graph=graph) for sample in samples]

    output_text = json.dumps(results, ensure_ascii=False, indent=2)
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(output_text, encoding="utf-8")
        print(f"[DONE] 已输出 {len(results)} 条评测结果至: {out_path}")
    else:
        print(output_text)


if __name__ == "__main__":
    main()
