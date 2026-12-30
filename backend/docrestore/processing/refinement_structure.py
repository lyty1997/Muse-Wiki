# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""普通文档精修的可逆结构变化。只认完整语法中的原位改写。"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from html import unescape
from itertools import accumulate

from markdown_it.token import Token

from docrestore.output.html_visibility import HTMLScope
from docrestore.output.markdown_refs import (
    DocumentReader, MarkdownDocument, markdown_lines, page_marker_candidates,
)


class _CheckDocument(MarkdownDocument):
    def visible_headings(self) -> Iterator[tuple[int, int, str]]:
        """纯文本标题可从现有节点读取。存在原生标签或混合标题时仍按整篇渲染。"""
        cursor = 0
        for marker in page_marker_candidates(self.text):
            if ("<" in self.text[cursor:marker.start()]
                    or any(mark in marker[1] for mark in ("<", ">", "--"))):
                break
            cursor = marker.end()
        else:
            if "<" not in self.text[cursor:] and not self.env:
                headings = _text_headings(self)
                if headings is not None:
                    yield from headings
                    return
        yield from super().visible_headings()


def _text_headings(doc: MarkdownDocument) -> list[tuple[int, int, str]] | None:
    headings = []
    for i, token in enumerate(doc.blocks):
        if token.type != "heading_open":
            continue
        inline = doc.blocks[i + 1]
        children = inline.children or []
        if (not token.map or inline.type != "inline" or len(children) != 1
                or children[0].type != "text"):
            return None
        title = " ".join(children[0].content.split())
        if title:
            headings.append((token.map[0], int(token.tag[1:]), title))
    return headings


class CheckDocuments:
    """一次同步比较私有。读取方不改写令牌、定义或位置，只保留本轮的两种语法视图。"""

    def __init__(self) -> None:
        self._parsed: dict[str, MarkdownDocument] = {}

    def __call__(self, text: str) -> MarkdownDocument:
        if text not in self._parsed:
            self._parsed[text] = _CheckDocument(text)
        return self._parsed[text]

    def project(self, source: str, clean: str, output: str, revised: str) -> None:
        # 比对用的第三份规范化文字不进入交付。逐份释放锚稿，避免四棵树同时驻留。
        anchored = {key: self._parsed[key] for key in (source, output)
                    if key in self._parsed}
        self._parsed.clear()
        for original, text in ((source, clean), (output, revised)):
            if text in self._parsed or original not in anchored:
                continue
            doc = anchored.pop(original)
            self._parsed[text] = (
                doc if original == text else _CheckDocument(text, projection_of=doc)
            )


@dataclass(frozen=True, slots=True)
class SourceBlock:
    """整篇中一个顶层块的字符范围，不含末尾分隔换行。"""

    start: int
    end: int
    raw: str
    tokens: tuple[Token, ...]
    independent: bool

    @property
    def kind(self) -> str:
        return self.tokens[0].type

    @property
    def plain_line(self) -> bool:
        """原始独立单行，排除不能按原位安全移动边界的结构和解码文本。"""
        return (
            self.independent and self.kind == "paragraph_open"
            and "\n" not in self.raw and "\r" not in self.raw
            and _plain(self.tokens[1]) == self.raw
        )


def source_blocks(doc: MarkdownDocument) -> list[SourceBlock] | None:
    """使用解析器的行号回切原字符串，无法完整覆盖时不猜位置。"""
    rows = markdown_lines(doc.text, keepends=True)
    offsets = list(accumulate(map(len, rows), initial=0))
    starts = [i for i, t in enumerate(doc.blocks) if not t.level and t.nesting >= 0]
    if not starts:
        return None if doc.text.strip(" \t\r\n") else []
    scope = HTMLScope()
    result = []
    end = 0
    for i, j in zip(starts, [*starts[1:], len(doc.blocks)], strict=True):
        tokens = tuple(doc.blocks[i:j])
        span = tokens[0].map
        if not span or not 0 <= span[0] < span[1] <= len(rows):
            return None
        start = offsets[span[0]]
        if start < end or doc.text[end:start].strip(" \t\r\n"):
            return None
        raw = doc.text[start:offsets[span[1]]].rstrip("\r\n")
        end = start + len(raw)
        independent = scope.at_root
        for token in tokens:
            scope.feed(doc.render(token))
        result.append(SourceBlock(
            start, end, raw, tokens, independent and scope.at_root,
        ))
    if doc.text[end:].strip(" \t\r\n"):
        return None
    return result


# Markdown 已确认为一个独立 HTML 块。以下只为完全配对的视觉代码表发放转换许可。
# 每次从当前位置消费一个格或一行，不能跨过未知属性、表注或单元格中的其他元素。
_HTML = re.I | re.ASCII
_TABLE = re.compile(r"""<table(?:[ \t]+border=(?:1|"1"|'1'))?>\s*""", _HTML)
_CELL = re.compile(r"<td>(?:<code>([^<]*)</code>|([^<]*))</td>\s*", _HTML)
_CODE = re.compile(
    r"(?:CONFIG_[A-Z0-9_]+=(?:[ymn]|-?\d+|0x[\da-fA-F]+|\"[^\"]*\")"
    r"|(?:async +)?def +[a-zA-Z_]\w*\([^()]*\):"
    r"|[a-zA-Z_]\w*(?:\.\w+)*\([^;]*\);)"
)


def _code_lines(raw: str) -> list[str] | None:
    table = _TABLE.match(raw)
    if not table:
        return None
    at = table.end()
    body = re.compile(r"<tbody>\s*", _HTML).match(raw, at)
    if body:
        at = body.end()
    row = re.compile(r"<tr>\s*", _HTML)
    close = re.compile(r"</tr>\s*", _HTML)
    width = 0
    lines: list[str] = []
    while start := row.match(raw, at):
        at = start.end()
        cells = []
        while cell := _CELL.match(raw, at):
            cells.append(unescape(cell[1] or cell[2] or ""))
            at = cell.end()
        stop = close.match(raw, at)
        width = width or len(cells)
        if not stop or width not in (1, 2) or len(cells) != width:
            return None
        if width == 2 and cells[0] != str(len(lines) + 1):
            return None
        line = cells[-1]
        if "\r" in line or "\n" in line:
            return None
        lines.append(line)
        at = stop.end()
    tail = r"</tbody>\s*</table>[ \t]*" if body else r"</table>[ \t]*"
    if len(lines) < 2 or not re.fullmatch(tail, raw[at:], _HTML):
        return None
    return lines if _code_evidence(lines) else None


def _code_evidence(lines: list[str]) -> bool:
    """单位括号或英文短语都不是代码证据，返回语句须承接本表中的函数。"""
    function = False
    for line in lines:
        body = line.strip(" \t")
        if _CODE.fullmatch(body):
            function = body.startswith(("def ", "async def "))
        elif not (function and line.startswith((" ", "\t")) and re.fullmatch(
            r"return +[^ \t].*", body,
        )):
            return False
    return True


def _same_code(original: SourceBlock, proposed: SourceBlock) -> bool:
    lines = _code_lines(original.raw)
    if not lines:
        return False
    fence = proposed.tokens[0]
    rows = markdown_lines(proposed.raw)
    return (
        rows[1:-1] == lines
        and re.fullmatch(r"[\w.+#-]*", fence.info.strip()) is not None
        and rows[0].startswith(fence.markup)
        and rows[-1].rstrip(" \t") == fence.markup
        and fence.content == "\n".join(lines) + "\n"
    )


def _plain(token: Token, *, bold: bool = False) -> str | None:
    """排除链接、注释、任务状态、硬换行和解码后才相同的字符。"""
    if token.type != "inline" or not token.children:
        return None
    text = []
    for child in token.children:
        if bold and child.type in {"strong_open", "strong_close"}:
            continue
        if child.type not in {"text", "softbreak"}:
            return None
        text.append("\n" if child.type == "softbreak" else child.content)
    value = "".join(text)
    return value if bold or value == token.content else None


def _joined(lines: list[str], output: str) -> bool:
    """只去掉软换行，西文词、单位和数字间至少保留一个分隔。"""
    if any(re.match(r"[^:：]{1,32}[:：]\s*\S", line) for line in lines[1:]):
        return False
    at = 0
    for i, line in enumerate(lines):
        if not line or line.strip() != line or not output.startswith(line, at):
            return False
        at += len(line)
        if i + 1 < len(lines):
            if output.startswith(" ", at):
                at += 1
            elif re.fullmatch(r"[\w.%-]", line[-1], re.ASCII) and re.fullmatch(
                r"[\w.%-]", lines[i + 1][0], re.ASCII,
            ):
                return False
    return len(lines) > 1 and len(output) == at


def change_kind(original: SourceBlock, proposed: SourceBlock) -> str | None:
    """只给可核实的非恒等映射命名，调用者先核对相同原文。"""
    if not original.independent or not proposed.independent:
        return None
    if original.kind == "html_block" and proposed.kind == "fence":
        return "code" if _same_code(original, proposed) else None
    if original.kind != "paragraph_open":
        return None
    lines = markdown_lines(original.raw)
    if not lines or _plain(original.tokens[1]) != "\n".join(lines):
        return None
    return _paragraph_change(original.raw, lines, proposed)


def _paragraph_change(raw: str, lines: list[str], proposed: SourceBlock) -> str | None:
    head = proposed.tokens[0]
    if head.type == "bullet_list_open":
        items = [t for t in proposed.tokens if t.type == "inline"]
        marked = [head.markup + " " + s for s in lines]
        if (len(lines) >= 2 and [_plain(t) for t in items] == lines
                and markdown_lines(proposed.raw) == marked):
            return "list"
    if head.type == "heading_open" and head.markup.startswith("#"):
        if (len(lines) == 1 and _plain(proposed.tokens[1]) == raw
                and proposed.raw == head.markup + " " + raw):
            return "heading"
    if head.type == "paragraph_open":
        node = proposed.tokens[1]
        if _plain(node) == proposed.raw and _joined(lines, proposed.raw):
            return "join"
        if (proposed.raw.replace("**", "") == raw
                and _plain(node, bold=True) == "\n".join(lines)):
            return "bold"
    return None


@dataclass(frozen=True, slots=True)
class StructureChange:
    kind: str
    original: tuple[int, int]
    proposed: tuple[int, int]


def _shape(doc: MarkdownDocument) -> tuple[dict[int, str], dict[int, int]]:
    """按顶层位置核对结构。两处换行或列表一增一减不能互相抵消。"""
    shape = {}
    breaks = {}
    index = -1
    previous = ""
    for token in doc.blocks:
        if not token.level and token.nesting >= 0:
            index += 1
            previous = token.type
            if previous in {"heading_open", "ordered_list_open", "bullet_list_open"}:
                shape[index] = previous
            if previous == "fence":
                shape[index] = "fence:" + token.content
        elif previous == "paragraph_open" and token.type == "inline":
            breaks[index] = sum(
                c.type in {"softbreak", "hardbreak"} for c in token.children or ()
            )
    return shape, breaks


def structure_changes(
    source: str, output: str, *, read: DocumentReader = MarkdownDocument,
) -> tuple[StructureChange, ...] | None:
    """空元组沿用普通编辑检查。发生结构恢复时必须能逐块回溯，None 表示拒绝。"""
    if source == output:
        return ()
    before, after = read(source), read(output)
    shapes, breaks = _shape(before)
    proposed, remaining = _shape(after)
    # 普通说明改写和已核准的补缺可能增加文字或行数，不能据此推断发生了合行。
    if shapes == proposed and all(
        count <= remaining.get(index, 0) for index, count in breaks.items()
    ):
        return ()
    left, right = source_blocks(before), source_blocks(after)
    if left is None or right is None or len(left) != len(right):
        return None
    changes = []
    for old, new in zip(left, right, strict=True):
        if old.kind == new.kind and old.raw == new.raw:
            continue
        kind = change_kind(old, new)
        if not kind:
            return None
        changes.append(StructureChange(
            kind, (old.start, old.end), (new.start, new.end),
        ))
    return tuple(changes)


def comparison_text(
    source: str, output: str, *, read: DocumentReader = MarkdownDocument,
) -> str | None:
    """只在记录核验中还原已证明的表示差异，交付和隐私核验都不使用替代文本。"""
    changes = structure_changes(source, output, read=read)
    if changes is None:
        return None
    if not changes:
        return output
    parts: list[str] = []
    at = 0
    for change in changes:
        start, end = change.proposed
        parts.extend((output[at:start], source[slice(*change.original)]))
        at = end
    parts.append(output[at:])
    return "".join(parts)
