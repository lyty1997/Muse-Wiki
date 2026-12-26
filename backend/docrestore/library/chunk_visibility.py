# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: Apache-2.0

"""从同版阅读稿推导可检索文字和图像位置，禁止解析或抓取外部资源。"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import dataclass
from html.parser import HTMLParser

from markdown_it.token import Token

from docrestore.output.markdown_refs import _EVIDENCE, _markdown_literals, placed_images

from .chunk_input import Document


@dataclass(frozen=True)
class Figure:
    unit: str
    block: str | None
    start: int | None
    end: int | None
    attachment: str | None
    caption: str | None
    reason: str | None


class _Hidden(HTMLParser):
    """保守屏蔽隐藏子树。按完整文档追踪跨行、跨块注释和容器。"""

    def __init__(self, text: str) -> None:
        super().__init__(convert_charrefs=False)
        self.starts = [0, *(m.end() for m in re.finditer("\n", text))]
        self.ranges: list[tuple[int, int]] = []
        self.tags: list[tuple[int, int]] = []
        self.stack: list[str] = []
        self.first = 0
        self.text = text
        self.feed(text)
        self.close()
        if self.stack:
            self.ranges.append((self.first, len(text)))

    def position(self) -> int:
        row, col = self.getpos()
        return self.starts[row - 1] + col

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]],
    ) -> None:
        attributes = dict(reversed(attrs))
        start = self.position()
        self.tags.append((start, start + len(self.get_starttag_text() or "")))
        hidden = (
            tag in {"script", "style", "template", "head", "noscript", "title"}
            or "hidden" in attributes
            or (attributes.get("aria-hidden") or "").lower() == "true"
            or re.search(r"(?i)(?:display\s*:\s*none|visibility\s*:\s*hidden)",
                         attributes.get("style") or "")
        )
        if hidden or (self.stack and self.stack[-1] == tag):
            if not self.stack:
                self.first = self.position()
            self.stack.append(tag)
            if tag in {"img", "input", "br", "hr", "meta", "link"}:
                self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        start = self.position()
        end = self.text.index(">", start) + 1
        self.tags.append((start, end))
        if self.stack and tag == self.stack[-1]:
            self.stack.pop()
            if not self.stack:
                self.ranges.append((self.first, end))

    def handle_comment(self, data: str) -> None:
        if not self.stack:
            start = self.position()
            prefix = 4 if self.text.startswith("<!--", start) else 2
            stop = self.text.find(">", start + prefix + len(data))
            self.ranges.append((start, stop + 1 if stop >= 0 else len(self.text)))


def _protect_literals(text: str) -> str:
    """围栏示例和公式中的标签不能开启或关闭正文的隐藏范围。"""
    if "<" not in text and "](" not in text:
        return text
    parts: list[str] = []
    cursor = 0
    for start, end in _markdown_literals(text, False):
        literal = text[start:end].replace("<", " ").replace("]", " ")
        parts.extend((text[cursor:start], literal))
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def _destinations(text: str) -> Iterator[tuple[int, int]]:
    """链接地址和标题不属于可见正文；按行内语法的位置去掉，保留标签。"""
    if "](" not in text:
        return
    tokens: list[Token] = []
    _EVIDENCE.inline.parse(text, _EVIDENCE, {}, tokens)
    for token in tokens:
        if token.type == "link_close" and "source_start" in token.meta:
            yield token.meta["source_start"], token.meta["source_end"]


class Visibility:
    """把展示层不应进入检索的区间投影回原字节；不在清洗后的文本中搜索。"""

    def __init__(self, doc: Document, data: bytes) -> None:
        self.figures: list[Figure] = []
        self.ranges: list[tuple[int, int]] = []
        self.ends: list[int] = []
        if doc.format in ("code", "txt"):
            return
        text = data.decode()
        protected = _protect_literals(text)
        markup = _Hidden(protected)
        hidden = markup.ranges
        spans = hidden + markup.tags
        spans.extend(_destinations(protected))
        self._images(doc, text, hidden, spans)
        self._merge(text, spans)

    def _images(
        self, doc: Document, text: str, hidden: list[tuple[int, int]],
        spans: list[tuple[int, int]],
    ) -> None:
        ends = [end for _, end in hidden]
        blocks = [block.span.start for _, block in doc.blocks]
        # 只有同一阅读块明确指向该附件，才可把图与正文关联。
        refs = {
            (uid, a.detail.get("name"), a.span.first_line)
            for uid, block in doc.blocks for a in block.anchors
            if a.kind == "attachment" and isinstance(a.detail.get("name"), str)
        }
        cursor = byte = 0
        for row, start, end, path, caption in placed_images(text):
            asset = doc.attachments.get(path)
            if (row is None or start is None or end is None or start < cursor
                    or not start < end <= len(text)):
                self.figures.append(Figure(
                    doc.id, None, None, None, asset, None, "UNLOCATED",
                ))
                continue
            left = byte + len(text[cursor:start].encode())
            right = left + len(text[start:end].encode())
            cursor, byte = end, right
            spans.append((start, end))
            i = bisect_right(ends, start)
            if i < len(hidden) and hidden[i][0] < end:
                continue
            j = bisect_right(blocks, left) - 1
            uid, block = doc.blocks[j]
            located = j >= 0 and right <= block.span.end
            reason = None
            if not located or (asset and (uid, path, row + 1) not in refs):
                reason = "UNLOCATED"
            elif not asset:
                reason = "UNAVAILABLE"
            elif not caption.strip():
                reason = "NO_CAPTION"
            self.figures.append(Figure(
                doc.id, uid if located else None, left, right, asset,
                caption.strip() or None, reason,
            ))
    def _merge(self, text: str, spans: list[tuple[int, int]]) -> None:
        # 合并重叠的图片标记与隐藏节点，每个字符只转换一次。
        cursor = byte = 0
        for start, end in sorted(spans):
            if end <= cursor:
                continue
            left = byte + len(text[cursor:start].encode())
            byte += len(text[cursor:end].encode())
            if start <= cursor and self.ranges:
                left = self.ranges.pop()[0]
            cursor = end
            self.ranges.append((left, byte))
        self.ends = [stop for _, stop in self.ranges]

    def visible(self, start: int, end: int) -> Iterator[tuple[int, int]]:
        i = bisect_right(self.ends, start)
        while i < len(self.ranges) and self.ranges[i][0] < end:
            a, b = self.ranges[i]
            if start < a:
                yield start, a
            start = b
            i += 1
        if start < end:
            yield start, end
