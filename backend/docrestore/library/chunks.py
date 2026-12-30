# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""C1 从已准入的固定阅读块生成可重建片段，既不发布也不调用模型。"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from importlib.metadata import version
from itertools import groupby
from typing import Literal

import regex
from pydantic import Field

from .chunk_input import Document, documents, invalid, require_current
from .chunk_visibility import Figure, Visibility
from .contracts import Contract, Principal
from .schema import connect
from .spans import Block, Lines, Table
from .store import Store
from .tables import AmbiguousTable, html_table

TARGET, LIMIT = 512, 1024
VERSION = (
    f"c1-v12:{TARGET}:{LIMIT}:regex-{version('regex')}:css-{version('tinycss2')}:"
    f"markdown-{version('markdown-it-py')}"
)
_GRAPHEME = regex.compile(r"\X")


class Root(Contract):
    source: str = Field(min_length=1)
    evidence: str = Field(min_length=1)


class Provenance(Contract):
    """受信的上游发布事实；原始来源身份只从实际修订生成。"""

    kind: Literal["opinion", "inference", "suggestion", "draft"]
    roots: tuple[Root, ...] = ()


@dataclass(frozen=True)
class Slice:
    block: str
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class Chunk:
    ordinal: int
    unit: str
    path: str
    headings: tuple[str, ...]
    parts: tuple[Slice, ...]
    context: tuple[Slice, ...] = ()

    @property
    def text(self) -> str:
        return "\n".join(p.text for p in (*self.context, *self.parts))


@dataclass(frozen=True)
class Exclusion:
    reason: str
    unit: str | None = None
    block: str | None = None
    start: int | None = None
    end: int | None = None


@dataclass(frozen=True)
class Manifest:
    source: str
    revision: str
    kind: str
    roots: frozenset[Root]
    chunks: tuple[Chunk, ...]
    figures: tuple[Figure, ...]
    excluded: tuple[Exclusion, ...]
    version: str = VERSION

    @property
    def count(self) -> int:
        return len(self.chunks)


def totals(manifests: Iterable[Manifest]) -> tuple[int, int]:
    """同版跨库只计一次。两份总结可以分别检索，但不能把共同依据算作两项。"""
    seen: dict[str, Manifest] = {}
    roots: set[Root] = set()
    for manifest in manifests:
        if manifest.version != VERSION or seen.setdefault(
            manifest.revision, manifest,
        ) != manifest:
            raise ValueError("分块规则或同版清单不一致")
        if manifest.count:
            roots.update(manifest.roots)
    return sum(item.count for item in seen.values()), len(roots)


def _split(text: str) -> Iterator[str]:
    """长段落只在完整扩展字素之后切，优先使用目标附近的句末。"""
    if len(text) <= LIMIT:
        yield text
        return
    start = sentence = 0
    for match in _GRAPHEME.finditer(text):
        if match.end() - start > TARGET and match.start() > start:
            stop = sentence if sentence - start >= TARGET // 2 else match.start()
            yield text[start:stop]
            start = stop
        if text[match.start()] in "。！？.!?\r\n":
            sentence = match.end()
    if start < len(text):
        yield text[start:]


def _size(parts: tuple[Slice, ...]) -> int:
    return sum(len(p.text) + 1 for p in parts)


class _Builder:
    def __init__(self) -> None:
        self.chunks: list[Chunk] = []
        self.figures: list[Figure] = []
        self.excluded: list[Exclusion] = []

    def add(self, doc: Document, data: bytes) -> None:
        self.doc = doc
        self.lines = Lines(data)
        self.visibility = Visibility(doc, self.lines)
        self.figures.extend(self.visibility.figures)
        self.excluded.extend(Exclusion(reason, doc.id) for reason in sorted(doc.missing)
                             if reason.startswith(("ATTACHMENT_", "EXTERNAL_IMAGE_")))
        self.pending: list[Slice] = []
        self.context: tuple[Slice, ...] = ()
        self.size = 0
        self.headings: tuple[str, ...] = ()
        for uid, block in doc.blocks:
            headings = tuple(doc.blocks[i][0] for i in block.headings)
            if headings != self.headings or block.kind == "heading":
                self.flush()
                self.headings = headings
            if block.span.end > len(data):
                raise invalid()
            table, head = block.table, 1  # Markdown 表由唯一的列头行开始。
            if block.kind == "html_table":
                # 固定版没有保存 scope，也可能误判省略。仅复核原块，不改写固定锚点。
                try:
                    table, head = html_table(self.lines, block.span)
                except AmbiguousTable:
                    table = None
            if table:
                self.table(uid, block, table, head)
            else:
                self.body(uid, block)
        self.flush()

    def flush(self) -> None:
        if any(p.text.strip() and self.visibility.has_body(p.start, p.end)
               for p in self.pending):
            self.chunks.append(Chunk(
                len(self.chunks), self.doc.id, self.doc.name, self.headings,
                tuple(self.pending), self.context,
            ))
        self.pending = []
        self.context = ()
        self.size = 0

    def push(
        self, parts: tuple[Slice, ...], headers: tuple[Slice, ...] = (),
    ) -> None:
        if not parts:
            return
        size = _size(parts)
        if self.pending and self.size + size > TARGET + 1:
            self.flush()
        if not self.pending:
            self.context = headers
            self.size = _size(headers)
        if self.size + size > LIMIT + 1:
            for part in parts:
                self.excluded.append(Exclusion(
                    "OVERSIZED", self.doc.id, part.block, part.start, part.end,
                ))
            self.flush()
            return
        self.pending.extend(parts)
        self.size += size

    def slices(self, uid: str, start: int, end: int) -> Iterator[Slice]:
        if start < 0 or end > len(self.lines.data) or end < start:
            raise invalid()
        for a, b in self.visibility.visible(start, end):
            yield Slice(uid, a, b, self.lines.data[a:b].decode())

    def table(self, uid: str, block: Block, table: Table, head: int) -> None:
        """只处理物理单元格。占位格不重复记事实，表头的重复引用另列。"""
        self.flush()
        if block.kind == "html_table" and table.cells:
            # 表题在首格之前，按原文可见范围保留一次，不当成每行重复的表头。
            start = table.cells[0].element.start
            self.push(tuple(self.slices(uid, block.span.start, start)))
            self.flush()
        headers: tuple[Slice, ...] = ()
        first = True
        has_data = False
        for number, cells in groupby(table.cells, key=lambda c: c.row):
            row = list(cells)
            if any(c.value.start < block.span.start or c.value.end > block.span.end
                   for c in row):
                raise invalid()
            parts = tuple(p for c in row for p in self.slices(
                uid, c.value.start, c.value.end,
            ))
            if number <= head:
                headers += parts
                continue
            if not any(p.text.strip() for p in parts):
                continue
            has_data = True
            if first and _size(headers) + _size(parts) <= LIMIT + 1:
                self.push(headers + parts)
                first = False
            else:
                self.push(parts, headers)
        if not has_data:
            self.push(headers)
        elif first:
            self.excluded.extend(Exclusion(
                "HEADER_WITHOUT_ROW", self.doc.id, p.block, p.start, p.end,
            ) for p in headers)
        self.flush()

    def body(self, uid: str, block: Block) -> None:
        start, end = block.span.start, block.span.end
        if block.kind == "text" and self.doc.format != "txt":
            self.excluded.append(Exclusion(
                "REFERENCE_DEFINITION", self.doc.id, uid, start, end,
            ))
            return
        if block.kind in ("fence", "code_block"):
            self.code(uid, block)
            return
        if block.kind == "code_line":
            self.push((Slice(uid, start, end, self.lines.read(block.span)),))
            return
        parts = tuple(self.slices(uid, start, end))
        if not parts:
            self.excluded.append(Exclusion(
                "NO_VISIBLE_TEXT", self.doc.id, uid, start, end,
            ))
            return
        if block.kind == "formula" or block.kind.endswith("_table"):
            self.flush()
            self.push(parts)
            self.flush()
            return
        self.prose(uid, block, parts)

    def code(self, uid: str, block: Block) -> None:
        self.flush()
        for i in range(block.span.first_line - 1, block.span.last_line):
            line = self.lines.rows(i, i + 1)
            if line.start == line.end:
                self.push((Slice(uid, line.start, line.end, ""),))
            else:
                self.push(tuple(self.slices(uid, line.start, line.end)))
        self.flush()

    def prose(self, uid: str, block: Block, parts: tuple[Slice, ...]) -> None:
        # 公式与正文共享一行时，不能将超长公式截成似乎可检索的残片。
        formulas = [a.span for a in block.anchors if a.kind == "formula"]
        if not formulas or _size(parts) <= LIMIT + 1:
            for part in parts:
                self.paragraph(uid, part.start, part.text)
            return
        cursor, end = block.span.start, block.span.end
        for formula in formulas:
            if not cursor <= formula.start <= formula.end <= end:
                raise invalid()
            for part in self.slices(uid, cursor, formula.start):
                self.paragraph(uid, part.start, part.text)
            self.push(tuple(self.slices(uid, formula.start, formula.end)))
            cursor = formula.end
        for part in self.slices(uid, cursor, end):
            self.paragraph(uid, part.start, part.text)

    def paragraph(self, uid: str, start: int, text: str) -> None:
        for portion in _split(text):
            end = start + len(portion.encode())
            self.push((Slice(uid, start, end, portion),))
            start = end


def build_manifest(
    store: Store, principal: Principal, source: str, revision: str,
    *, provenance: Provenance | None = None,
) -> Manifest:
    """不接受暂存或任意正文。推论等类型由受信内部调用者提供，不从成稿推断。"""
    builder = _Builder()
    if provenance is None:
        kind = "record"
        roots = frozenset([Root(source=source, evidence=revision)])
    else:
        kind = provenance.kind
        roots = frozenset(provenance.roots)
        if kind in {"draft", "suggestion"}:
            builder.excluded.append(Exclusion("NOT_PUBLISHED"))
            roots = frozenset()
        elif kind == "inference" and not roots:
            builder.excluded.append(Exclusion("MISSING_ROOT"))
    if not builder.excluded:
        for doc, data in documents(store, principal, source, revision):
            builder.add(doc, data)
    with store.lock, connect(store.path) as db:
        require_current(store, db, principal, source, revision)
    return Manifest(source, revision, kind, roots, tuple(builder.chunks),
                    tuple(builder.figures), tuple(builder.excluded))
