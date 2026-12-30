# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""从同版阅读稿推导可检索文字和图像位置，禁止解析或抓取外部资源。"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import dataclass

from docrestore.output.html_visibility import overlaps
from docrestore.output.markdown_refs import ReadingDocument

from .chunk_input import Document
from .spans import Lines


@dataclass(frozen=True)
class Figure:
    unit: str
    block: str | None
    start: int | None
    end: int | None
    attachment: str | None
    caption: str | None
    reason: str | None


class Visibility:
    """把展示层不应进入检索的区间投影回原字节；不在清洗后的文本中搜索。"""

    def __init__(self, doc: Document, lines: Lines) -> None:
        self.figures: list[Figure] = []
        self.ranges: list[tuple[int, int]] = []
        self.ends: list[int] = []
        self.body: list[tuple[int, int]] | None = None
        if doc.format in ("code", "txt"):
            return
        document = ReadingDocument(lines.data.decode())
        self.body = document.body_ranges()
        self.ranges = document.non_body()
        tables = [(b.span.start, b.span.end) for _, b in doc.blocks
                  if b.kind == "html_table"]
        if tables:
            _, prefixes = lines.html_tables
            self.ranges.extend((a, b) for a, b in prefixes if overlaps(tables, a, b))
        self._images(doc, document)
        self._merge()

    def _images(self, doc: Document, document: ReadingDocument) -> None:
        blocks = [block.span.start for _, block in doc.blocks]
        # 只有同一阅读块明确指向该附件，才可把图与正文关联。
        refs = {
            (uid, a.detail.get("name"), a.span.first_line)
            for uid, block in doc.blocks for a in block.anchors
            if a.kind == "attachment" and isinstance(a.detail.get("name"), str)
        }
        for line, image, path in document.images():
            asset = doc.attachments.get(path)
            if image is None:
                self.figures.append(Figure(
                    doc.id, None, None, None, asset, None, "UNLOCATED",
                ))
                continue
            left, right, caption = image.start, image.end, image.display_alt
            self.ranges.append((left, right))
            if not image.visible:
                continue
            j = bisect_right(blocks, left) - 1
            located = j >= 0 and right <= doc.blocks[j][1].span.end
            uid = doc.blocks[j][0] if located else None
            reason = None
            if uid is None or (asset and (uid, path, line) not in refs):
                reason = "UNLOCATED"
            elif not asset:
                reason = "UNAVAILABLE"
            elif not caption.strip():
                reason = "NO_CAPTION"
            self.figures.append(Figure(
                doc.id, uid, left, right, asset,
                caption.strip() or None, reason,
            ))

    def _merge(self) -> None:
        ranges, self.ranges = sorted(self.ranges), []
        for a, b in ranges:
            if self.ranges and a <= self.ranges[-1][1]:
                first, last = self.ranges.pop()
                a, b = first, max(last, b)
            self.ranges.append((a, b))
        self.ends = [stop for _, stop in self.ranges]

    def has_body(self, start: int, end: int) -> bool:
        return self.body is None or overlaps(self.body, start, end)

    def visible(self, start: int, end: int) -> Iterator[tuple[int, int]]:
        i = bisect_right(self.ends, start)
        while i < len(self.ranges) and self.ranges[i][0] < end:
            a, b = self.ranges[i]
            if start < a and self.has_body(start, a):
                yield start, a
            start = b
            i += 1
        if start < end and self.has_body(start, end):
            yield start, end
