# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# This file contains material from the public DocRestore baseline at
# 19ca6b1444758d076d5c3e66b78f68d0066a4694. Original portions remain under Apache-2.0.
# DocRestore Pro modified this file after 2026-07-03.

# Copyright 2026 @lyty1997
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""xlsx 导出器（D4）：``document.md`` → Excel，走 openpyxl。

`document.md` 里的表格**一律是 HTML ``<table>``**（LLM prompt 默认保留 HTML 原样，
`table_dedup.py` 也按 ``<tr>/<td>`` 去重）。HTML 表本身携带行列与 ``colspan/rowspan``——
它就是结构化 IR，无需 pipeline 旁路。本导出器在**下载环节**解析每个 ``<table>`` →
单元格矩阵 + 合并区，openpyxl **每表一 sheet**；可保真的数字单元格转数值；合并区
``merge_cells``。文档无表 → 退化为单 ``Document`` sheet（每非空 markdown 行一行，
产物非空便于派生断言）。

openpyxl 是纯 Python 依赖（无系统库）：**惰性导入** fail-closed
（:class:`ExportToolUnavailable`）——注册表启动时导入本模块，顶层不 import openpyxl。
详见 ``docs/zh/export-mode.md`` §9.1。
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, TypeAlias

from docrestore.output.doc_meta_sidecar import (
    INCOMPLETE_ENTITY_NOTICE, has_entity_check_notice,
)
from docrestore.output.exporters.base import (
    ExportFailed,
    ExportToolUnavailable,
)
from docrestore.output.exporters.html_table import RawCell
from docrestore.output.exporters.html_table import build_grid as _build_grid
from docrestore.output.exporters.html_table import parse_tables as _parse_tables
from docrestore.output.markdown_refs import markdown_lines

if TYPE_CHECKING:
    from openpyxl.worksheet.worksheet import Worksheet

logger = logging.getLogger(__name__)

# 仅识别普通十进制写法，保留带前导零的编号和非 ASCII 字形。
_INT_RE = re.compile(r"-?[1-9][0-9]*|0")
_FLOAT_RE = re.compile(r"-?(?:[1-9][0-9]*|0)\.[0-9]+")
_MAX_DIGITS = 15
_MIN_POSITIVE = 2.2251e-308
_MAX_CELL_CHARS = 32767
#: 退化文本 sheet 的最大行数（挡超大文档失控写盘）
_MAX_TEXT_ROWS = 5000

#: 单元格值的联合类型（openpyxl 接受 str/int/float）
CellValue: TypeAlias = str | int | float


def _coerce_cell(text: str) -> CellValue:
    """先核对 Excel 精度，再做数值转换，避免长编号舍入或极小读数变零。"""
    if _INT_RE.fullmatch(text):
        return int(text) if len(text.removeprefix("-")) <= _MAX_DIGITS else text
    if _FLOAT_RE.fullmatch(text):
        digits = text.removeprefix("-").replace(".", "").lstrip("0")
        if len(digits) <= _MAX_DIGITS:
            value = float(text)
            if not digits or abs(value) >= _MIN_POSITIVE:
                return value
    return text


def _write_cell(sheet: Worksheet, row: int, column: int, value: CellValue) -> None:
    """在 openpyxl 截短长文本、推断公式或错误值之前确定交付类型与容量。"""
    if isinstance(value, str) and len(value) > _MAX_CELL_CHARS:
        raise ValueError(f"第 {row} 行第 {column} 列超过单元格上限 {_MAX_CELL_CHARS}")
    cell = sheet.cell(row=row, column=column, value=value)
    if isinstance(value, str):
        cell.data_type = "s"


class XlsxExporter:
    """``document.md`` → xlsx（openpyxl，每表一 sheet）。"""

    suffix = "xlsx"
    tool = "openpyxl"

    def ensure_available(self) -> None:
        """openpyxl 不可导入 → fail-closed。"""
        try:
            import openpyxl  # noqa: F401, PLC0415 — 惰性导入仅做可用性探测
        except ImportError as exc:
            raise ExportToolUnavailable(self.tool) from exc

    def export(
        self,
        doc_md: Path,
        assets_dir: Path,  # noqa: ARG002 — xlsx 不嵌图，仅消费表格文本
        out_path: Path,
    ) -> None:
        """解析 ``doc_md`` 的 HTML 表 → openpyxl 工作簿；无表则落正文 sheet。"""
        try:
            import openpyxl  # noqa: PLC0415 — 惰性导入，避免缺依赖时整体起不来
        except ImportError as exc:
            raise ExportToolUnavailable(self.tool) from exc

        markdown = doc_md.read_text(encoding="utf-8")
        tables = _parse_tables(markdown)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            workbook = openpyxl.Workbook()
            default_sheet = workbook.active  # 去掉默认空 sheet
            if default_sheet is not None:
                workbook.remove(default_sheet)
            if tables:
                if has_entity_check_notice(markdown):
                    notice = workbook.create_sheet("脱敏提示")
                    notice["A1"] = INCOMPLETE_ENTITY_NOTICE
                    notice.column_dimensions["A"].width = 90
                for idx, rows in enumerate(tables, 1):
                    sheet = workbook.create_sheet(f"Table {idx}")
                    _fill_table_sheet(sheet, rows)
            else:
                _fill_text_sheet(workbook.create_sheet("Document"), markdown)
            workbook.save(str(out_path))
        except Exception as exc:  # noqa: BLE001 — openpyxl 异常统一 fail-closed
            raise ExportFailed(self.tool, self.suffix, str(exc)[:500]) from exc


def _fill_table_sheet(sheet: Worksheet, rows: list[list[RawCell]]) -> None:
    """把一张表写入 openpyxl sheet（含数值转换与合并区）。"""
    cells, merges = _build_grid(rows)
    for (r, c), text in cells.items():
        _write_cell(sheet, r + 1, c + 1, _coerce_cell(text))
    for r1, c1, r2, c2 in merges:
        sheet.merge_cells(
            start_row=r1 + 1, start_column=c1 + 1,
            end_row=r2 + 1, end_column=c2 + 1,
        )


def _fill_text_sheet(sheet: Worksheet, markdown: str) -> None:
    """无表退化：每非空 markdown 行写入 A 列一行（产物非空）。"""
    row = 1
    for line in markdown_lines(markdown):
        stripped = line.strip()
        if not stripped:
            continue
        if row > _MAX_TEXT_ROWS:
            logger.warning(
                "xlsx 无表退化 sheet 正文超 %d 行已截断，余下行未导出", _MAX_TEXT_ROWS,
            )
            notice = f"（已截断：正文超过 {_MAX_TEXT_ROWS} 行，余下行未导出）"
            _write_cell(sheet, row, 1, notice)
            break
        _write_cell(sheet, row, 1, stripped)
        row += 1
