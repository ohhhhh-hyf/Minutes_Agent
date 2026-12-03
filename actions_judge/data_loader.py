"""数据加载器：预留 Excel 读取接口与占位样本模板。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import openpyxl

from schemas import JudgeSample

# 后续对接 Excel 时，按实际表头修改此映射即可
DEFAULT_COLUMN_MAP = {
    "sample_id": "sample_id",
    "meeting_transcript": "meeting_transcript",   # 会议原文列
    "user_ground_truth": "user_ground_truth",     # 用户标记待办列
    "model_output_todo": "model_output_todo",     # 模型输出待办列
}


def load_samples_from_excel(
    excel_path: str | Path,
    *,
    sheet_name: str | None = None,
    column_map: dict[str, str] | None = None,
) -> list[JudgeSample]:
    """从 Excel 读取待办评测样本（预留标准接口，支持自定义列名映射）。"""
    path = Path(excel_path)
    if not path.exists():
        raise FileNotFoundError(f"Excel 文件不存在: {path}")

    col_cfg = {**DEFAULT_COLUMN_MAP, **(column_map or {})}
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb[sheet_name] if sheet_name else wb.active
        rows = ws.iter_rows(values_only=True)
        headers_raw = next(rows, None)
        if not headers_raw:
            return []
        headers = [str(h).strip() if h is not None else "" for h in headers_raw]
        header_index = {name: idx for idx, name in enumerate(headers) if name}

        required_cols = (
            col_cfg["meeting_transcript"],
            col_cfg["user_ground_truth"],
            col_cfg["model_output_todo"],
        )
        missing = [c for c in required_cols if c not in header_index]
        if missing:
            raise ValueError(f"Excel 缺少必要列: {missing}，当前表头: {headers}")

        samples: list[JudgeSample] = []
        id_col = col_cfg["sample_id"]
        for row_num, row in enumerate(rows, start=2):
            def _cell(col_name: str) -> Any:
                idx = header_index.get(col_name)
                if idx is None or idx >= len(row):
                    return ""
                return row[idx] if row[idx] is not None else ""

            transcript = str(_cell(col_cfg["meeting_transcript"])).strip()
            if not transcript:
                continue

            sample_id = str(_cell(id_col)).strip() if id_col in header_index else ""
            samples.append(
                JudgeSample(
                    sample_id=sample_id or f"row_{row_num}",
                    meeting_transcript=transcript,
                    user_ground_truth=_cell(col_cfg["user_ground_truth"]),
                    model_output_todo=_cell(col_cfg["model_output_todo"]),
                )
            )
        return samples
    finally:
        wb.close()


def get_placeholder_samples() -> list[JudgeSample]:
    """占位样本（未接 Excel 时可直接用于调试流程；替换为空位数据即可跑）。"""
    return [
        JudgeSample(
            sample_id="placeholder_1",
            meeting_transcript="{{在此填入会议原文，或通过 --excel 从表格读取}}",
            user_ground_truth="{{在此填入用户标记待办，或通过 --excel 从表格读取}}",
            model_output_todo="{{在此填入模型输出的待办 JSON，或通过 --excel 从表格读取}}",
        )
    ]
