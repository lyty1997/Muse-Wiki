# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""按 Markdown 提供的 HTML 节点追踪隐藏子树，坐标始终对齐输入。"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from html import unescape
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


# HTML 13.1.2.4。每行描述“当前元素可在哪些后继开始前结束”。
# 仅检查栈顶，逐层闭合。嵌套的列表或表格自身构成边界，不能越过它去找同名祖先。
_SECTIONS = {"thead", "tbody", "tfoot"}
_ROWS = _SECTIONS | {"tr"}
_TABLE_CONTENT = _ROWS | {"colgroup"}
_IMPLIED_GROUP = {"tr": "tbody", "col": "colgroup"}
_CLOSE_BEFORE = {
    "li": {"li"},
    "dt": {"dt", "dd"},
    "dd": {"dt", "dd"},
    "p": set(
        "address article aside blockquote dd details dialog div dl dt fieldset "
        "figcaption figure footer form h1 h2 h3 h4 h5 h6 header hgroup hr li "
        "main menu nav ol p "
        "pre search section table ul".split()
    ),
    "rt": {"rt", "rp"},
    "rp": {"rt", "rp"},
    "option": {"option", "optgroup", "hr"},
    "optgroup": {"optgroup", "hr"},
    "caption": _TABLE_CONTENT | {"col"},
    "colgroup": _TABLE_CONTENT,
    "thead": {"tbody", "tfoot"},
    "tbody": {"tbody", "tfoot"},
    "tr": _ROWS,
    "td": _ROWS | {"td", "th"},
    "th": _ROWS | {"td", "th"},
}
_HEAD_CONTENT = {
    "base", "link", "meta", "noscript", "script", "style", "template", "title",
}
# WHATWG 解析器的活动格式列表。此处只投影显隐，不构造或移动 DOM。
_FORMATTING = frozenset(
    "a b big code em font i nobr s small strike strong tt u".split()
)
_FORMAT_BOUNDARIES = {"applet", "caption", "marquee", "object", "td", "template", "th"}
_P_BOUNDARIES = _FORMAT_BOUNDARIES | {"button", "html", "table"} | _CLOSE_BEFORE["p"]
# 格式结束时只弹出它所辖的普通行内元素。HTML 的特殊元素分隔结构，不能随之出栈。
_SPECIAL = _P_BOUNDARIES | _TABLE_CONTENT | _HEAD_CONTENT | {
    "body", "center", "dir", "frameset", "head", "iframe", "listing", "noembed",
    "noframes", "plaintext", "select", "summary", "textarea", "xmp",
}


@dataclass(frozen=True, slots=True)
class GeneratedTag:
    """零宽标签。偏移指向原文中打开标记之前或关闭标记之后。"""

    offset: int
    tag: str
    closing: bool = False
    inline: bool = False


@dataclass(frozen=True, slots=True)
class Exclusion:
    """使一段文字不能充当正文的打开事件。可选结束标签不改变它的身份。"""

    tag: str
    attributes: tuple[tuple[str, str], ...]


@dataclass(slots=True, eq=False)
class _Element:
    """一次真实或生成的打开事件。同名同深度再次进入也不能复用身份。"""

    tag: str
    index: int
    exclusion: Exclusion | None = None

    @property
    def hides(self) -> bool:
        return self.exclusion is not None


class HTMLScope(HTMLParser):
    """为原文区间和渲染记录提供相同的开闭事件，不合成或改写源字符。"""

    def __init__(self, *, convert_charrefs: bool = True) -> None:
        super().__init__(convert_charrefs=convert_charrefs)
        self._elements: list[_Element] = []
        self._formatting: list[_Element] = []
        self._paused: dict[_Element, list[_Element]] = {}
        self._markers = [0]
        self._hidden = 0

    @property
    def hidden(self) -> bool:
        return self._hidden > 0

    @property
    def at_root(self) -> bool:
        """块界没有继承的容器、活动格式或未消费的标签。"""
        return not (self._elements or self._formatting or self.rawdata)

    def is_open(self, tag: str) -> bool:
        nodes = self._formatting if tag in _FORMATTING else self._elements
        return any(node.tag == tag for node in reversed(nodes))

    def hidden_tag(self, tag: str, attributes: dict[str, str | None]) -> bool:
        return hidden_element(tag, attributes)

    def exclusions(self) -> tuple[Exclusion, ...]:
        """从仍然生效的结构和格式读取排除依据，不含已经暂停的格式。"""
        if not self.hidden:
            return ()
        return tuple(
            node.exclusion for scope in (self._elements, self._formatting)
            for node in scope if node.exclusion is not None
        )

    def _end_paragraph(self, *, explicit: bool) -> None:
        """段尾只关闭当前作用域内的 p。能穿过行内子节点，不能越过按钮或表格。"""
        for node in reversed(self._elements):
            if node.tag == "p":
                self._end(node, explicit=explicit)
                return
            if node.tag in _P_BOUNDARIES:
                return

    def close_before(self, tag: str) -> None:
        if tag in _CLOSE_BEFORE["p"]:
            self._end_paragraph(explicit=False)
        while self._elements:
            top = self._elements[-1].tag
            # 段落可随父元素一起结束，例如末格中的段落紧接下一行。
            parent_ends = (
                top == "p" and len(self._elements) > 1
                and tag in _CLOSE_BEFORE.get(self._elements[-2].tag, ())
            )
            if not (parent_ends or tag in _CLOSE_BEFORE.get(top, ())
                    or (top == "head" and tag not in _HEAD_CONTENT)):
                break
            self._pop(explicit=False)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._open(tag, attrs)

    def _reconstruct(self) -> None:
        """段尾弹出的格式遇到正文时，在当前父节点内恢复。"""
        for node in reversed(self._formatting):
            if node.index != -1:
                break
            node.index = len(self._elements)

    def _pause_pending(self, table: _Element) -> None:
        """表题与行格有格式隔离标记。待恢复的格式不能冒充整表的祖先。"""
        start = len(self._formatting)
        while start > self._markers[-1] and self._formatting[start - 1].index == -1:
            start -= 1
        if start < len(self._formatting):
            paused = self._paused[table] = self._formatting[start:]
            del self._formatting[start:]
            self._change_hidden(-sum(n.hides for n in paused), explicit=False)

    def _open(
        self, tag: str, attrs: list[tuple[str, str | None]],
    ) -> _Element | None:
        self.close_before(tag)
        # table 的直接子行或列可省略分组开始标签，显式的组尾仍会结束其子树。
        # 只建立作用域，不产生虚构的源字符或位置。
        if (self._elements and self._elements[-1].tag == "table"
                and tag in _IMPLIED_GROUP):
            group = _IMPLIED_GROUP[tag]
            self._elements.append(_Element(group, len(self._elements)))
            self.opened(group, [])
        exclusion = None
        attributes = dict(reversed(attrs))
        if self.hidden_tag(tag, attributes):
            # 浏览器保留首次声明，省略值等同空字符串。比较记录时不依赖属性顺序。
            effective = tuple(sorted((k, v or "") for k, v in attributes.items()))
            exclusion = Exclusion(tag, effective)
        # 结束同名格式可能连带弹出普通子节点。先结束，再恢复仍活动的格式并记下新深度。
        if tag in {"a", "nobr"}:
            self._end_format(tag, explicit=False)
        node = _Element(tag, len(self._elements), exclusion)
        if tag == "table":
            self._pause_pending(node)
        elif tag not in _P_BOUNDARIES and tag not in _TABLE_CONTENT:
            self._reconstruct()
        if tag in _FORMATTING:
            # 段尾可能弹出格式元素，下一处正文仍会重建它。只在当前标记内匹配。
            self._formatting.append(node)
        else:
            if tag in _FORMAT_BOUNDARIES:
                self._markers.append(len(self._formatting))
            self._elements.append(node)
        if node.hides:
            self._change_hidden(1, explicit=False)
        self.opened(tag, attrs)
        if tag in VOID_TAGS:
            self._pop(explicit=False)
            return None
        return node

    def handle_endtag(self, tag: str) -> None:
        self._close_tag(tag, explicit=True)

    def _close_tag(self, tag: str, *, explicit: bool) -> None:
        if tag in _FORMATTING:
            self._end_format(tag, explicit=explicit)
            return
        if tag == "p":
            self._end_paragraph(explicit=explicit)
            return
        # 先核实父元素存在。孤立结束标签不能截断真正跨块的隐藏子树。
        for node in reversed(self._elements):
            if node.tag == tag:
                self._end(node, explicit=explicit)
                return

    def _end_format(self, tag: str, *, explicit: bool) -> None:
        for i in range(len(self._formatting) - 1, self._markers[-1] - 1, -1):
            node = self._formatting[i]
            if node.tag != tag:
                continue
            # 旧格式已离开结构栈时，只需移除待恢复身份。仍在栈内时，普通子节点随它
            # 一同结束。后开的活动格式则保留在列表里，遇到正文或新链接时再恢复。
            if node.index >= 0:
                while (len(self._elements) > node.index
                       and self._elements[-1].tag not in _SPECIAL):
                    self._pop(explicit=False)
                for child in self._formatting[i + 1:]:
                    if child.index == len(self._elements):
                        child.index = -1
            self._leave(self._formatting.pop(i), explicit=explicit)
            return

    def _end(self, node: _Element, *, explicit: bool) -> None:
        # HTML 可能提前结束 Markdown 的段落。后开的兄弟节点或同名节点不归它所有。
        if (node.index >= len(self._elements)
                or self._elements[node.index] is not node):
            return
        while len(self._elements) > node.index + 1:
            self._pop(explicit=False)
        self._pop(explicit=explicit)

    def handle_data(self, data: str) -> None:
        if data:
            self._reconstruct()
        # head 与 body 的交界也可能只有正文，标签和空白均可省略。
        if (self._elements and self._elements[-1].tag == "head"
                and data.strip(" \t\n\r\f")):
            self._pop(explicit=False)

    def _pop(self, *, explicit: bool) -> None:
        node = self._elements[-1]
        if node.tag in _FORMAT_BOUNDARIES:
            start = self._markers.pop()
            while len(self._formatting) > start:
                self._leave(self._formatting.pop(), explicit=False)
        self._leave(node, explicit=explicit)
        # 格式列表与结构栈相互独立。只分离当前父节点内的后缀，等待下一次正文。
        for active in reversed(self._formatting):
            if 0 <= active.index < len(self._elements):
                break
            active.index = -1
        self._elements.pop()
        if paused := self._paused.pop(node, None):
            self._formatting.extend(paused)
            self._change_hidden(sum(n.hides for n in paused), explicit=explicit)

    def _leave(self, node: _Element, *, explicit: bool) -> None:
        if node.tag not in VOID_TAGS:
            self.closing(node.tag, explicit)
        if node.hides:
            self._change_hidden(-1, explicit=explicit or node.tag in VOID_TAGS)

    def _change_hidden(self, delta: int, *, explicit: bool) -> None:
        previous = self.hidden
        self._hidden += delta
        if previous != self.hidden:
            self.visibility_changed(self.hidden, explicit=explicit)

    def finish_optional(self) -> None:
        while self._elements and self._elements[-1].tag in _CLOSE_BEFORE:
            self._pop(explicit=False)

    def opened(self, tag: str, attrs: list[tuple[str, str | None]], /) -> None:
        """进入元素，空元素只产生这一个事件。"""

    def closing(self, tag: str, explicit: bool, /) -> None:
        """离开元素前，当前元素的可见性仍有效。"""

    def visibility_changed(self, hidden: bool, *, explicit: bool) -> None:
        """结构作用域和活动格式合并后，只有最外层显隐变化才建立原文边界。"""


class HiddenHTML(HTMLScope):
    """按完整文档追踪跨行、跨块注释和容器。"""

    def __init__(
        self, text: str, *, convert_charrefs: bool = False,
        generated: Iterable[GeneratedTag] = (),
    ) -> None:
        super().__init__(convert_charrefs=convert_charrefs)
        self.starts = [0, *(m.end() for m in re.finditer("\n", text))]
        self.ranges: list[tuple[int, int]] = []
        self.tags: list[tuple[int, int]] = []
        self.first = 0
        self.text = text
        self.boundaries = iter(generated)
        self.boundary = next(self.boundaries, None)
        self.scopes: list[_Element | None] = []
        self.at = self.token_end = self.cursor = 0
        self.feed(text)
        self.close()
        self._advance(len(text))
        if self.hidden:
            self.ranges.append((self.first, len(text)))

    def _advance(self, start: int) -> None:
        """按原文顺序合并两类事件。分段 feed 可能因未决字符引用滞后于实际块边界。"""
        while self.boundary is not None and self.boundary.offset <= start:
            event = self.boundary
            self._move(event.offset)
            self.boundary = next(self.boundaries, None)
            # 生成标签不占原文字节，不能切开原生标签或注释，也不能关闭外层子树。
            if event.inline:
                if self.at >= self.token_end:
                    if event.closing:
                        self._close_tag(event.tag, explicit=False)
                    else:
                        self._open(event.tag, [])
            elif not event.closing:
                node = self._open(event.tag, []) if self.at >= self.token_end else None
                self.scopes.append(node)
            elif (node := self.scopes.pop()) is not None:
                # 不在注释或跨行原生标签内部切开原文。
                self.at = max(self.at, self.token_end)
                if node.tag == "p":
                    self._end_paragraph(explicit=False)
                else:
                    self._end(node, explicit=False)
        self._move(start)

    def _move(self, position: int) -> None:
        # 事件之间的文字（含段间换行）会恢复格式。原生标签内部的字符不参与。
        if position > max(self.cursor, self.token_end):
            self._reconstruct()
        self.at = self.cursor = position

    def _start(self) -> int:
        row, col = self.getpos()
        self._advance(self.starts[row - 1] + col)
        return self.at

    def handle_data(self, data: str) -> None:
        if self._elements and self._elements[-1].tag == "head":
            self.at = self._start() + len(data) - len(data.lstrip(" \t\n\r\f"))
            super().handle_data(data)

    def handle_entityref(self, name: str) -> None:
        self.handle_data(unescape(f"&{name};"))

    def handle_charref(self, name: str) -> None:
        self.handle_data(unescape(f"&#{name};"))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        start = self._start()
        self.token_end = start + len(self.get_starttag_text() or "")
        self.tags.append((start, self.token_end))
        super().handle_starttag(tag, attrs)

    def visibility_changed(self, hidden: bool, *, explicit: bool) -> None:
        if hidden:
            self.first = self.token_end if explicit else self.at
        else:
            end = self.token_end if explicit else self.at
            self.ranges.append((self.first, end))

    def handle_endtag(self, tag: str) -> None:
        start = self._start()
        self.token_end = self.text.index(">", start) + 1
        self.tags.append((start, self.token_end))
        super().handle_endtag(tag)

    def handle_comment(self, data: str) -> None:
        start = self._start()
        prefix = 4 if self.text.startswith("<!--", start) else 2
        stop = self.text.find(">", start + prefix + len(data))
        self.token_end = stop + 1 if stop >= 0 else len(self.text)
        if not self.hidden:
            self.ranges.append((start, self.token_end))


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
