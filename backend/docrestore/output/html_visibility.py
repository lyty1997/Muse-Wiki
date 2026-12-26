# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: Apache-2.0

"""按 Markdown 提供的 HTML 节点追踪隐藏子树，坐标始终对齐输入。"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Iterator
from html.parser import HTMLParser

VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})

_GLOBAL = {"inherit", "initial", "revert", "revert-layer", "unset"}
_DISPLAY = {
    "none", "contents", "block", "inline", "run-in", "flow", "flow-root",
    "inline-block", "list-item", "flex", "inline-flex", "grid", "inline-grid",
    "table", "inline-table", "table-row", "table-cell", "table-row-group",
    "table-header-group", "table-footer-group", "table-column", "table-column-group",
    "table-caption", "ruby", "ruby-base", "ruby-text", "ruby-base-container",
    "ruby-text-container",
}


def _hidden_value(name: str, value: str) -> bool | None:
    """只判定直接值。未知或无效的声明不能覆盖已识别的声明。"""
    if value in _GLOBAL:
        return False
    if name == "display":
        if value in _DISPLAY:
            return value == "none"
        if re.fullmatch(r"(inline|block) (flow|flow-root|flex|grid|table|ruby)", value):
            return False
    if name == "visibility" and value in {"visible", "hidden", "collapse"}:
        return value != "visible"
    return None


def hidden_style(style: str) -> bool:
    """仅解析当前元素的内联声明，不执行表达式或访问外部样式。"""
    if not style:
        return False
    # 只识别 Markdown 图片地址的独立 OCR 客户端不需要 CSS 依赖。
    from tinycss2 import parse_blocks_contents

    applied: dict[str, tuple[bool, bool]] = {}
    for decl in parse_blocks_contents(style, skip_comments=True, skip_whitespace=True):
        if decl.type != "declaration":
            continue
        name = decl.lower_name
        if name not in {"display", "visibility", "opacity"}:
            continue
        if not decl.important and name in applied and applied[name][0]:
            continue
        tokens = [t for t in decl.value if t.type != "whitespace"]
        if name == "opacity" and len(tokens) == 1 and tokens[0].type in {
            "number", "percentage",
        }:
            hidden = tokens[0].value <= 0
        elif all(t.type == "ident" for t in tokens):
            hidden = _hidden_value(name, " ".join(t.lower_value for t in tokens))
        else:
            continue
        if hidden is not None:
            applied[name] = decl.important, hidden
    return any(hidden for _, hidden in applied.values())


def hidden_element(tag: str, attributes: dict[str, str | None]) -> bool:
    """阅读、图注、切片和保真检查共用显式隐藏规则。"""
    return (
        tag in {"script", "style", "template", "head", "noscript", "title"}
        or "hidden" in attributes
        or (attributes.get("aria-hidden") or "").strip().lower() == "true"
        or hidden_style(attributes.get("style") or "")
    )


def overlaps(ranges: list[tuple[int, int]], start: int, end: int) -> bool:
    """有序、不相交的半开区间与指定范围是否相交。"""
    i = bisect_left(ranges, (end,))
    return i > 0 and ranges[i - 1][1] > start


class HiddenHTML(HTMLParser):
    """保守屏蔽隐藏子树。按完整文档追踪跨行、跨块注释和容器。"""

    def __init__(self, text: str, *, convert_charrefs: bool = False) -> None:
        super().__init__(convert_charrefs=convert_charrefs)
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
        hidden = hidden_element(tag, attributes)
        if tag in VOID_TAGS:
            # 空元素没有后代，但它自身仍可能是一张不应入清单的图片。
            if hidden and not self.stack:
                self.ranges.append(self.tags[-1])
            return
        if hidden or (self.stack and self.stack[-1] == tag):
            if not self.stack:
                self.first = self.position()
            self.stack.append(tag)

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


def byte_ranges(
    original: str, spans: list[tuple[int, int]],
) -> Iterator[tuple[int, int]]:
    """按原文转换，剔除交叠部分。遮蔽字符和容器前缀与原文字节宽度可能不同。"""
    cursor = byte = 0
    for start, end in sorted(spans):
        if end <= cursor:
            continue
        start = max(cursor, start)
        left = byte + len(original[cursor:start].encode())
        byte = left + len(original[start:end].encode())
        yield left, byte
        cursor = end
