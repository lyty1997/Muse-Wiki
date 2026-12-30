# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""由来源生成正例与反例，测试数据只在临时目录存在。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from docrestore.processing.code_assembly import CodeColumn, CodeLine
from docrestore.processing.code_file_grouping import PageColumn
from docrestore.processing.ide_meta_extract import IDEMeta, PathCandidate


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def manuscript(count: int = 80, *, figures: bool = True) -> str:
    def page(i: int) -> str:
        marker = f"<!-- page: frame-{i:03}.jpg -->"
        title = f"## 第 {i} 节"
        lines = [
            f"步骤 {i}.{k} 检查单元 {i * 7 + k} 的累计水量，"
            f"保留约 {i * 11 + k} mL 并核对阀门和上次的观测值。"
            for k in range(1, 6)
        ]
        body = "\n".join(lines)
        image = f"\n\n![示意图 {i}](images/item-{i}.png)" if figures else ""
        return f"{marker}\n\n{title}\n\n{body}{image}"

    return "\n\n".join(page(i) for i in range(1, count + 1))


def images(root: Path, count: int) -> Path:
    folder = root / "images"
    folder.mkdir()
    for i in range(1, count + 1):
        with Image.new("RGB", (2, 2), (i, 112, 220)) as tile:
            tile.save(folder / f"item-{i}.png")
    return folder


def columns(count: int) -> list[PageColumn]:
    result = []
    for i in range(count):
        name = f"module_{digest(str(i))[:12]}.py"
        path = f"src/{name}"
        text = f"sample = {i}"
        candidate = PathCandidate(path, name, "python", "breadcrumb", 0.99)
        meta = IDEMeta(
            column_index=0, filename=name, path=path, language="python",
            tab_readable=True, breadcrumb_readable=True, path_confidence=0.99,
            path_candidates=[candidate],
        )
        column = CodeColumn(0, (0, 0, 800, 600), text, [CodeLine(1, text, 0)], 12, 18)
        result.append(PageColumn(f"frame-{i}", 0, meta, column))
    return result


@dataclass(frozen=True)
class Change:
    name: str
    source: str
    reply: str
    expected: str

    def classify(self, actual: str) -> str:
        if actual == self.expected:
            return "correct"
        if actual == self.source:
            return "rejected_valid"
        return "accepted_invalid" if actual == self.reply else "unexpected"


def changes() -> tuple[Change, ...]:
    title = "操作步骤"
    body = "请保留原始读数。"
    field1, field2 = "流量：12 mL", "流量：36 mL"
    source = "\n\n".join((title, body, field1, field2))
    bold = source.replace(body, f"**{body}**")
    heading = "## " + source
    broken = source.replace(body, body[:3] + "\n" + body[3:])
    items = f"{body}\n\n{field1}\n{field2}"
    listing = f"{body}\n\n- {field1}\n- {field2}"
    code = ["def scale(value):", "    return value * 2"]
    table = "<table>" + "".join(
        f"<tr><td>{i}</td><td><code>{line}</code></td></tr>"
        for i, line in enumerate(code, 1)
    ) + "</table>"
    fenced = "```python\n" + "\n".join(code) + "\n```"
    repeated = f"{field1}\n\n内部资料\n\n{field2}\n\n内部资料"
    return (
        Change("bold", source, bold, bold),
        Change("heading", source, heading, heading),
        Change("join", broken, source, source),
        Change("list", items, listing, listing),
        Change("code", table, fenced, fenced),
        Change("delete", source, source.removesuffix("\n\n" + field2), source),
        Change("unit", source, source.replace("36 mL", "36 L"), source),
        Change("unproven_footer", repeated, repeated.replace("\n\n内部资料", ""),
               repeated),
        Change("mixed", source, bold.removesuffix("\n\n" + field2), bold),
        Change("hidden", source, source.replace(field2, f"<i hidden>{field2}</i>"),
               source),
    )


@dataclass(frozen=True)
class Inference:
    """独立账本按已知来源判定所需推理，冷跑和损坏后不能空返回。"""

    inputs: tuple[str, ...]
    preprocessed: tuple[int, ...]
    recognized: tuple[int, ...]
    verified: tuple[int, ...]
    delivered: tuple[str, ...]

    def verify(
        self, *, expected: tuple[str, ...], pre: tuple[int, ...], vl: tuple[int, ...],
    ) -> None:
        assert self.inputs
        assert len(expected) == len(self.inputs)
        assert self.preprocessed == pre
        assert self.recognized == vl
        assert self.verified == tuple(range(len(self.inputs)))
        assert self.delivered == expected
