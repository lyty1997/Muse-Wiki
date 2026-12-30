# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""按 Markdown 的实际块类型定位可展示的表、图片和归并器插入的页锚。"""

from __future__ import annotations

import hashlib
import re
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from copy import copy
from dataclasses import dataclass
from heapq import merge
from html import escape
from html.parser import HTMLParser
from io import StringIO
from types import FunctionType
from typing import ParamSpec, cast
from urllib.parse import unquote
from uuid import uuid4

from markdown_it import MarkdownIt
from markdown_it.common.html_blocks import block_names
from markdown_it.renderer import RendererHTML
from markdown_it.rules_block import StateBlock, html_block, reference
from markdown_it.rules_block.fence import make_fence_rule
from markdown_it.rules_block.table import getLine, table as parse_table
from markdown_it.rules_core import StateCore
from markdown_it.rules_inline import (
    StateInline, autolink, backtick, html_inline,
    escape as parse_escape,
    image as parse_image, link as parse_link,
)
from markdown_it.token import Token
from markdown_it.utils import EnvType, OptionsDict

from docrestore.output.html_visibility import (
    GeneratedTag, HTMLScope, HiddenHTML, byte_ranges, overlaps,
)
from docrestore.output.inline_marks import configure_marks, in_label
from docrestore.source_formats import preview_key


def _reference_label(label: str) -> str:
    """与 micromark 的 normalizeIdentifier 一致，只折叠 Markdown 空白。"""
    return re.sub(r"[ \t\r\n]+", " ", label).strip(" ").lower().upper()


_Params = ParamSpec("_Params")


def _reference_rule(rule: Callable[_Params, bool]) -> Callable[_Params, bool]:
    """markdown-it-py 4.x 的三条规则直接导入规范化函数，没有实例级配置。

    用原规则和独立命名空间注册，连静默探测也使用同一个键。不能修改依赖的
    模块全局，也不能等到令牌生成后再消歧，那时重复定义和未匹配的正文已经丢失。
    """
    if (not isinstance(rule, FunctionType)
            or "normalizeReference" not in rule.__code__.co_names):
        raise RuntimeError("markdown-it-py 引用规则不兼容")
    namespace = {**rule.__globals__, "normalizeReference": _reference_label}
    return cast(Callable[_Params, bool], FunctionType(
        rule.__code__, namespace, rule.__name__, rule.__defaults__, rule.__closure__,
    ))


_parse_definition = _reference_rule(reference)
image = _reference_rule(parse_image)
link = _reference_rule(parse_link)


def _with_position(
    rule: Callable[[StateInline, bool], bool], *, edges_only: bool = False,
) -> Callable[[StateInline, bool], bool]:
    """语法识别成功时记下起点，避免行内代码等节点吞掉的换行造成后续漂移。"""
    def tracked(state: StateInline, silent: bool) -> bool:
        start, count = state.pos, len(state.tokens)
        matched = rule(state, silent)
        # 未配对的反引号也会消费输入，但不产生代码节点。
        if matched and not silent and len(state.tokens) > count:
            if rule is link or rule is autolink:
                # push 可能先提交待处理的普通文字。链接内格式独立保留各自的边界。
                opener = next(t for t in state.tokens[count:] if t.type == "link_open")
                opener.meta["edge"] = start
                state.tokens[-1].meta["edge"] = state.pos - 1
                if edges_only:
                    return True
            if rule is link:
                # 只排除目标和标题，保留链接文字内的证据。
                start = state.md.helpers.parseLinkLabel(state, start, True) + 1
            state.tokens[-1].meta["source_start"] = start
            state.tokens[-1].meta["source_end"] = state.pos
        return matched

    return tracked


# 与阅读锚点共用定界规则。逐对消费转义，只到首个未转义的结束符。
# 阅读侧按 UTF-8 字节定位，行内解析器按字符定位，两者都按 ASCII 判断空白和数字。
MATH_PATTERN = (
    rb"(?P<display>\$\$(?:[^$\\]++|\\[\s\S]|\$(?!\$))++\$\$"
    rb"|\\\[(?:[^\\]++|\\[^\[\]])++\\\])"
    rb"|(?P<inline>\$(?![\s$])(?:[^$\\\r\n]++|\\[^\r\n]"
    rb"|(?:\r\n?+|\n)(?![ \t]*[\r\n]))++(?<!\s)\$(?!\d)"
    rb"|\\\((?:[^\\]++|\\[^()])++\\\))"
)
_MATH = re.compile(MATH_PATTERN.decode("ascii"), re.ASCII)


def _inline_formula(state: StateInline, silent: bool) -> bool:
    """连同定界符消费已配对的公式，避免内部示例先被解析成图片或标签。"""
    if state.src[state.pos] not in "$\\":
        return False
    match = _MATH.match(state.src, state.pos, state.posMax)
    if not match:
        return False
    if not silent:
        state.push("math_inline", "", 0).content = match[0]
    state.pos = match.end()
    return True


_MATH_FENCE = make_fence_rule(
    markers=("$",), min_markers=2, exact_match=True,
    token_type="math_flow", disallow_marker_in_info=("$",),  # noqa: S106
)


def _display_formula(state: StateBlock, start: int, stop: int, silent: bool) -> bool:
    """复用围栏的缩进、容器和行号判定，只接受顶层成对的独占行双美元号。"""
    pos = state.bMarks[start] + state.tShift[start]
    if state.level or not state.src.startswith("$$", pos):
        return False
    if state.src[pos:state.eMarks[start]].rstrip(" \t") != "$$":
        return False
    # 普通代码围栏允许文末自动闭合。用独立的令牌列表试读，不能让残缺公式吃掉后文。
    trial = copy(state)
    trial.tokens = []
    if not _MATH_FENCE(trial, start, stop, False):
        return False
    last = trial.line - 1
    if (last <= start + 1 or state.is_code_block(last)
            or not trial.tokens[0].content.strip()):
        return False
    end = state.bMarks[last] + state.tShift[last]
    if state.src[end:state.eMarks[last]].rstrip(" \t") != "$$":
        return False
    if not silent:
        state.line = trial.line
        state.tokens.extend(trial.tokens)
    return True


_TABLE_START = re.compile(r"<table(?=[\t >]|$)", re.I)


def _table_limit(state: StateBlock, start: int, stop: int) -> int | None:
    """只限制表格最后一段的终点。空行和独立页标仍由原解析器分块。"""
    if state.tokens:
        pending = state.tokens[-1].meta.get("table_limit")
        if isinstance(pending, int) and start < pending <= stop:
            return pending
    pos = state.bMarks[start] + state.tShift[start]
    if not _TABLE_START.match(state.src, pos, state.eMarks[start]):
        return None
    tags = _HTMLSpans()
    for row in range(start, stop):
        if state.isEmpty(row):
            continue
        if state.sCount[row] < state.blkIndent:
            break
        # 空行后重新起表由下一块处理，不能重复扫描后续全文或越过普通正文和围栏。
        if row > start and state.isEmpty(row - 1):
            pos = state.bMarks[row] + state.tShift[row]
            if (_TABLE_START.match(state.src, pos, state.eMarks[row])
                    or not html_block(state, row, stop, True)):
                break
        tags.feed(state.getLines(row, row + 1, state.blkIndent, True))
        if tags.finished and not tags.stack and not tags.literal:
            return row + 1
    return None


def _complete_table(state: StateBlock, start: int, stop: int, silent: bool) -> bool:
    """独立的 OCR 表格以最外层闭合行结束。其余 HTML 仍遵循原解析器。"""
    if silent or state.is_code_block(start):
        return False
    limit = _table_limit(state, start, stop)
    if limit is None or not html_block(state, start, limit, False):
        return False
    if state.line < limit:
        state.tokens[-1].meta["table_limit"] = limit
    elif state.line < stop and not state.isEmpty(state.line):
        state.tokens[-1].meta["separate_after"] = True
    return True


def configure_html_tables(parser: MarkdownIt) -> MarkdownIt:
    """独立的 OCR 表格只消费到闭合行。跨页脱敏窗口另有未闭合围栏的处理。"""
    parser.block.ruler.before("html_block", "complete_table", _complete_table)
    return parser


def _document_start(state: StateCore) -> None:
    """与 micromark 一致，仅解析视图略过开头的 BOM。行映射仍用原文。"""
    state.src = state.src.removeprefix("\ufeff")


def _same_inline_input(raw: str) -> bool:
    """独立行会先剥首尾空白、再按文首规则去 BOM。块内原串必须逐字等同。"""
    return raw == raw.strip().removeprefix("\ufeff")


FOOTNOTE_LABEL = rb"\[\^(?:[^\[\]\\ \t\r\n]++|\\[^\r\n \t])++\]"
_NOTE = re.compile(FOOTNOTE_LABEL.decode("ascii") + ":")


def _definition(state: StateBlock, start: int, stop: int, silent: bool) -> bool:
    """在容器前缀被还原前记录定义列。脚注首行的第一个方括号属于脚注标号。"""
    if not _parse_definition(state, start, stop, silent):
        return False
    if not silent and state.md.options.get("inline_definitions"):
        pos = state.bMarks[start] + state.tShift[start]
        state.tokens[-1].meta["column"] = pos - state.src.rfind("\n", 0, pos) - 1
    return True


def _footnote(state: StateBlock, start: int, stop: int, silent: bool) -> bool:
    """脚注是容器。首行从标号之后开始，所有子块相对父容器再缩进四列。"""
    pos = state.bMarks[start] + state.tShift[start]
    marker = _NOTE.match(state.src, pos, state.eMarks[start])
    if state.is_code_block(start) or marker is None:
        return False
    if silent:
        return True
    line = state.bMarks[start], state.tShift[start], state.sCount[start]
    indent, level, tight = state.blkIndent, state.level, state.tight
    state.blkIndent += 4
    # 阅读器把脚注就地包在 div 中。保留容器边界，才能区分脚注内外的下一张图。
    container = state.push("footnote_open", "div", 1)
    first = len(state.tokens)
    state.bMarks[start] = state.skipSpaces(marker.end())
    state.tShift[start] = 0
    state.sCount[start] = state.blkIndent
    try:
        # 不预设首块为段落。围栏、引用定义和嵌套列表都须在容器内完成识别。
        state.md.block.tokenize(state, start, stop)
        container.map = [start, state.line]
        if first < len(state.tokens):
            token = state.tokens[first]
            if token.map and token.map[0] == start:
                token.meta["footnote"] = True
        state.push("footnote_close", "div", -1)
    finally:
        state.bMarks[start], state.tShift[start], state.sCount[start] = line
        state.blkIndent, state.level, state.tight = indent, level, tight
    return True


def configure_markdown(parser: MarkdownIt) -> MarkdownIt:
    """精修、资料库和导出共用表格与公式范围，不把公式正文解析为 HTML。"""
    parser.core.ruler.before("normalize", "document_start", _document_start)
    parser.block.ruler.before(
        "reference", "footnote", _footnote, {"alt": ["paragraph", "reference"]},
    )
    parser.block.ruler.at("reference", _definition)
    parser.inline.ruler.at("image", image)
    parser.inline.ruler.at("link", link)
    parser.inline.ruler.before("escape", "math_inline", _inline_formula)
    parser.add_render_rule("math_inline", RendererHTML.text)
    parser.block.ruler.before(
        "fence", "math_flow", _display_formula, {"alt": ["paragraph", "reference"]},
    )
    parser.add_render_rule("math_flow", RendererHTML.code_block)
    return configure_html_tables(parser)


_TASK = re.compile(r"\[[ xX\t]\](?=[ \t\r\n])")


def _task_markers(state: StateCore) -> None:
    """与 micromark 一样仅在列表项的首段开头识别任务框，不重分 HTML 等块。"""
    for i, block in enumerate(state.tokens):
        if (block.type == "inline" and i >= 2
                and state.tokens[i - 1].type == "paragraph_open"
                and state.tokens[i - 2].type == "list_item_open"
                and _TASK.match(block.content)):
            # 等长遮蔽。行内令牌仍按原位定位，也不会误绑定同名的 [x] 引用。
            block.meta["source_content"] = block.content
            block.meta["checked"] = block.content[1] in "xX"
            block.content = "   " + block.content[3:]


def _source_parser(*, definitions: bool = False) -> MarkdownIt:
    """实际文档统一按阅读语法识别。派生视图只决定保留哪些位置和如何输出。"""
    parser = configure_markdown(MarkdownIt(
        "commonmark", {
            "store_labels": True, "inline_definitions": definitions,
        },
    ).enable("table"))
    configure_marks(parser)
    parser.inline.ruler.at("autolink", _with_position(autolink, edges_only=True))
    parser.core.ruler.before("inline", "task_markers", _task_markers)
    for name, rule in (
        ("image", in_label(image)), ("link", link), ("html_inline", html_inline),
        ("backticks", backtick), ("math_inline", _inline_formula),
    ):
        parser.inline.ruler.at(name, _with_position(rule))
    return parser


def _table_with_rows(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    """在列表、引用的缩进信息被还原前，记录解析器实际使用的每一行。"""
    first = len(state.tokens)
    matched = parse_table(state, start, end, silent)
    if matched and not silent:
        for token in state.tokens[first:]:
            if token.type == "tr_open" and token.map:
                token.meta["source_row"] = getLine(state, token.map[0])
    return matched


def _reading_parser() -> MarkdownIt:
    """定位和投影共用同一块语法，包括原表行和引用定义。"""
    parser = _source_parser(definitions=True)
    parser.block.ruler.at(
        "table", _table_with_rows, {"alt": ["paragraph", "reference"]},
    )
    return parser


_PARSER = _source_parser()
_READING = _reading_parser()
_PROJECT_BLOCKS = _reading_parser().disable(["inline", "text_join"])
# 取格时须在 text_join 把转义并入普通文字之前保留它的原文位置。
_TABLE_LITERALS = _source_parser().disable(["text_join", "literal_links"])
_TABLE_LITERALS.inline.ruler.at("escape", _with_position(parse_escape))
_EVIDENCE = _source_parser()
_EVIDENCE.inline.ruler.at("autolink", _with_position(autolink))
_LITERAL = re.compile(r"^<(/?)(code|pre|textarea|template|title|script|style)\b", re.I)
_TABLE_CLOSE = r"</table[ \t\r\n\f]*>"
TABLE_RE = re.compile(r"<table\b[^>]*>.*?" + _TABLE_CLOSE, re.DOTALL | re.IGNORECASE)
_NEWLINE = re.compile(r"\r\n?|\n")
_TABLE_BOUNDARY = re.compile(r"<table(?=[\s>/])|" + _TABLE_CLOSE, re.I)
# 先匹配固定前缀 <!--，再向前看五个字符，拒绝其前紧挨非换行符的情况。
# 这样正则引擎可以直接搜索固定前缀，无需对每个正文字符做行首判断。
# 冒号后的第一格是分隔符。再往后的空格和普通大于号都可能属于真实页名。
_PAGE_LINE = re.compile(
    r"<!--(?<![^\r\n]<!--)[ \t]*page:[ \t]?"
    r"((?:(?!-->)[^\r\n])+?)[ \t]*-->[ \t]*(?=[\r\n]|\Z)",
)


def html_image_attributes(attrs: list[tuple[str, str | None]]) -> dict[str, str | None]:
    """同名属性只取首个。引号内的首尾 ASCII 空白不属于图片地址。"""
    values = dict(reversed(attrs))
    if src := values.get("src"):
        values["src"] = src.strip(" \t\n\r\f")
    return values


class VisibleHTMLText(HTMLParser):
    """取得渲染后 HTML 的可见文字，用于忽略纯格式差异。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "br":
            self.parts.append(" ")
        elif tag == "img":
            self.parts.append(html_image_attributes(attrs).get("alt") or "")

    def text(self) -> str:
        return " ".join("".join(self.parts).split())


class TableText(VisibleHTMLText):
    """表题与格值共用块间隔。行内格式不得拆开一个读数。"""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in block_names or tag == "pre":
            self.parts.append(" ")
        else:
            super().handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag in block_names or tag == "pre":
            self.parts.append(" ")


class HTMLTableRows(HTMLScope):
    """按实际开闭事件收集外表，保留行序、空单元格与原始跨度。"""

    def __init__(self, *, image_alt: bool = True) -> None:
        super().__init__()
        self.image_alt = image_alt
        self.depth = 0
        self.rows: list[list[tuple[str, str, str]]] = []
        self.row: list[tuple[str, str, str]] | None = None
        self.cell: TableText | None = None
        self.spans = ("1", "1")
        self.nested: list[tuple[int, int, str, str, str, str]] = []
        self._segment = 0

    def hidden_tag(self, _tag: str, _attributes: dict[str, str | None], /) -> bool:
        # 成稿保留原表，精修的可见记录由调用方筛选后送入。
        return False

    def _nested_boundary(self, tag: str, spans: tuple[str, str] = ("", "")) -> None:
        """另存内表结构和相邻边界之间的文字，不能从已折叠的外格文字反推。"""
        if self.row is None or self.cell is None:
            return
        parts = self.cell.parts
        text = " ".join("".join(parts[self._segment:]).split())
        self.nested.append((len(self.rows), len(self.row), text, tag, *spans))
        self._segment = len(parts)
        self.cell.handle_data(" ")

    def opened(self, tag: str, attrs: list[tuple[str, str | None]], /) -> None:
        if tag == "table":
            self.depth += 1
        if tag in {"th", "td"} and self.row is not None:
            values = dict(reversed(attrs))
            spans = (values.get("rowspan") or "1", values.get("colspan") or "1")
            if self.depth == 1:
                self.spans = spans
                self.cell = TableText()
                self._segment = 0
            else:
                self._nested_boundary(tag, spans)
        elif self.depth == 1 and tag == "tr":
            self.row = []
        elif self.depth > 1 and tag in {"table", "tr"}:
            self._nested_boundary(tag)
        elif self.cell is not None:
            if tag == "img" and not self.image_alt:
                # 输出格值不含图片时仍保留边界，不能拼接两侧的数字。
                self.cell.handle_data(" ")
            else:
                self.cell.handle_starttag(tag, attrs)

    def closing(self, tag: str, _explicit: bool, /) -> None:
        if self.cell is not None:
            self.cell.handle_endtag(tag)
        if self.depth > 1 and tag in {"table", "tr", "th", "td"}:
            self._nested_boundary("/" + tag)
        if tag == "table":
            self.depth -= 1
        elif self.depth == 1 and tag in {"th", "td"} and self.cell is not None:
            if self.row is not None:
                self.row.append((self.cell.text(), *self.spans))
            self.cell = None
        elif self.depth == 1 and tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None

    def handle_data(self, data: str) -> None:
        if self.cell is not None:
            self.cell.handle_data(data)


def _rendered_text(html: str) -> str:
    parser = VisibleHTMLText()
    parser.feed(html)
    parser.close()
    return parser.text()


def rendered_inline_text(text: str, *, env: dict[str, object] | None = None) -> str:
    """独立行内片段沿用完整文档的语法。已有令牌的调用方直接用原节点。"""
    return _rendered_text(_PARSER.renderInline(text, env))


def inline_text_ranges(
    raw: bytes, env: dict[str, object],
) -> Iterator[tuple[int, int]]:
    """按解析器消费的字符区间推进原文字节坐标，保留 CRLF 和容器缩进。"""
    if not any(mark in raw for mark in (b"\x60", b"<", b"]")):
        yield 0, len(raw)
        return
    text = raw.decode()
    tokens: list[Token] = []
    _EVIDENCE.inline.parse(text, _EVIDENCE, env, tokens)
    cursor = offset = 0
    literal: list[str] = []
    for token in tokens:
        # 公式本身仍是待定位的证据，只屏蔽其中看似图片或标签的内容。
        if token.type == "math_inline" or "source_start" not in token.meta:
            continue
        start, end = token.meta["source_start"], token.meta["source_end"]
        if end <= start:
            continue
        begin = offset + len(text[cursor:start].encode())
        if not literal and begin > offset:
            yield offset, begin
        if token.type == "html_inline" and (tag := _LITERAL.match(token.content)):
            name = tag[2].lower()
            if not tag[1]:
                literal.append(name)
            elif literal and name == literal[-1]:
                literal.pop()
        offset = begin + len(text[start:end].encode())
        cursor = end
    if not literal and offset < len(raw):
        yield offset, len(raw)


def markdown_lines(text: str, *, keepends: bool = False) -> list[str]:
    """对齐 Markdown 行号。只认 CR、LF、CRLF，保留原文中的 Unicode 分隔符。"""
    lines = StringIO(text, newline="")
    return lines.readlines() if keepends else [line.rstrip("\r\n") for line in lines]


def markdown_blocks(
    text: str, kinds: Collection[str],
) -> Iterator[tuple[int, int, Token]]:
    yield from _block_ranges(text, _PARSER.parse(text), kinds)


def _block_ranges(
    text: str, blocks: list[Token], kinds: Collection[str],
) -> Iterator[tuple[int, int, Token]]:
    """将 Markdown 块的行区间转换为原文字符区间，半开区间包含行末换行。"""
    starts = [0, *(m.end() for m in _NEWLINE.finditer(text)), len(text)]
    for token in blocks:
        if token.type in kinds and token.map:
            yield starts[token.map[0]], starts[token.map[1]], token


def page_marker_candidates(text: str) -> Iterator[re.Match[str]]:
    """独立页标行可能位于跨页结构内。候选仅供比较、避让，不能证明来源。"""
    return _PAGE_LINE.finditer(text)


def page_marker_names(text: str) -> set[str]:
    """独立页标行的名称候选，其中也可能含有代码示例。"""
    return {m[1] for m in page_marker_candidates(text)}


def unique_marker_ranges(
    text: str, page_names: Collection[str], start: int,
) -> list[tuple[int, int]]:
    """只登记从 start 起出现且全篇唯一的已知页标，不能把同名示例排除在保护之外。"""
    if not page_names:
        return []
    if start > 0:
        # 不能切片后匹配。start 可能在行中，前一字符仍参与行首判定。
        added = [m for m in _PAGE_LINE.finditer(text, start) if m[1] in page_names]
        if not added:
            return []
        first = added[0]
        if len(added) == 1 and text.find(first[1], 0, first.start()) < 0:
            return [first.span()]
        if len(added) > 1 and all(m[1] == first[1] for m in added):
            return []
    return [
        m.span() for m in iter_page_markers(text, page_names, unique_only=True)
        if m.start() >= start
    ]


def registered_page_names(
    text: str, page_keys: Collection[str] | None,
) -> list[str] | None:
    """按行序仅返回本册登记且当前唯一的页名。None 表示历史未登记。"""
    if page_keys is None:
        return None
    counts = Counter(m[1] for m in page_marker_candidates(text))
    return [name for name, count in counts.items()
            if count == 1 and preview_key(name) in page_keys]


def page_marker_sections(text: str) -> tuple[list[str], list[str]]:
    """仅比较成稿前后的页标行和间隔文字，保留开头、空页、重复及跨围栏的候选。"""
    parts = _PAGE_LINE.split(text)
    return parts[1::2], parts[::2]


def iter_page_markers(
    text: str, page_names: Collection[str] = (), *, unique_only: bool = False,
) -> Iterator[re.Match[str]]:
    """登记的独立锚行可跨越围栏。没有名单的历史文本才按顶层 HTML 注释识别。"""
    candidates = list(page_marker_candidates(text))
    if not candidates:
        return
    counts = Counter(candidate[1] for candidate in candidates)
    if page_names:
        for candidate in candidates:
            name = candidate[1]
            if name not in page_names:
                continue
            if counts[name] > 1:
                if unique_only:
                    continue
                raise ValueError("登记页锚与同名示例无法区分")
            yield candidate
        return
    starts = [0, *(m.end() for m in _NEWLINE.finditer(text))]
    examples = html_example_rows(text)
    html_lines = {starts[token.map[0]] for token in _PARSER.parse(text)
                  if token.type == "html_block" and token.level == 0 and token.map
                  and token.map[0] not in examples
                  and token.map[1] == token.map[0] + 1
                  and token.content.lstrip().startswith("<!--")}
    for candidate in candidates:
        if unique_only and counts[candidate[1]] != 1:
            continue
        if candidate.start() in html_lines:
            yield candidate


class _HTMLSpans(HTMLParser):
    """从临时渲染结果取回通过 Markdown 和 HTML 语法识别的最外层区间。"""

    def __init__(
        self, marker: str | None = None, targets: tuple[str, ...] = ("table",),
    ) -> None:
        super().__init__()
        self.marker = marker
        self.targets = targets
        self.finished = False
        self.stack: list[tuple[str, int | None]] = []
        self.literal: list[str] = []
        self.closed: int | None = None
        self.spans: list[tuple[int, int]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.targets and not self.literal:
            offset = dict(attrs).get(self.marker) if self.marker else None
            self.stack.append((tag, int(offset) if offset else None))
        elif tag in {"code", "pre", "textarea", "template", "title", "script", "style"}:
            self.literal.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if self.literal:
            if tag == self.literal[-1]:
                self.literal.pop()
        elif self.stack and tag == self.stack[-1][0]:
            _, start = self.stack.pop()
            self.finished = not self.stack
            self.closed = None if self.stack else start
        elif self.marker and tag.startswith(self.marker) and self.closed is not None:
            end = int(tag.removeprefix(self.marker))
            self.spans.append((self.closed, end))
            self.closed = None


def _html_spans(
    text: str, boundaries: re.Pattern[str], targets: tuple[str, ...],
) -> Iterator[tuple[int, int]]:
    """仅在副本标记原始偏移，围栏、公式、属性和注释中的标签不能参与配对。"""
    marker = "drspan-" + uuid4().hex + "-"

    def mark(boundary: re.Match[str]) -> str:
        # 无引号属性和空结束标签既不闭合引用/注释，也不改变原表的块类型。
        if boundary[0].startswith("</"):
            return f"{boundary[0]}</{marker}{boundary.end()}>"
        return f"{boundary[0]} {marker}={boundary.start()} "

    parser = _HTMLSpans(marker, targets)
    parser.feed(_PARSER.render(boundaries.sub(mark, text)))
    parser.close()
    yield from parser.spans


def rendered_tables(text: str) -> Iterator[re.Match[str]]:
    """返回可以按原文回查的实际外层表格。"""
    if "<table" not in text.lower():
        return
    for start, end in _html_spans(text, _TABLE_BOUNDARY, ("table",)):
        match = TABLE_RE.fullmatch(text, start, end)
        if match is not None:
            yield match


def table_contents(text: str) -> Iterator[tuple[re.Match[str], str]]:
    """保留原文匹配。格值仅解释真实标签，代码和公式中的实体也须按字面取值。"""
    view: str | None = None
    literals = _markdown_literals(text, html_blocks=False, escapes=True)
    left = right = 0
    for table in rendered_tables(text):
        if view is None:
            view, _ = table_source(text)
        start, end = table.span()
        parts: list[str] = []
        for match in _TABLE_SPECIAL.finditer(text, start, end):
            pos = match.start()
            if match[0] == "&":
                while right <= pos:
                    left, right = next(literals, (len(text), len(text)))
                if pos < left:
                    continue
                entity = "&amp;"
            elif view[pos] == "<":
                continue
            else:
                entity = "&lt;"
            parts.extend((view[start:pos], entity))
            start = match.end()
        parts.append(view[start:end])
        yield table, "".join(parts)


_TABLE_SPECIAL = re.compile("[<&]")


def table_source(text: str) -> tuple[str, list[tuple[int, int]]]:
    """取格和定位共用等长结构视图。仅引用前缀从原文摘录排除，字面标签仍是正文。"""
    blocks = _PARSER.parse(text)
    view = markdown_html(text, blocks=blocks)
    if not re.search(r"[\r\n][ \t]*>", text):
        return view, []
    # 每个已识别的引用层只消费自己的一层标记，包括空行和跨块表。
    # 原生 HTML 格内的比较符即便独占一行，也不属于额外的引用层。
    lines = re.split(r"(\r\n?|\n)", text)
    ends: dict[int, int] = {}
    prefix = re.compile(r"[ \t]*>")
    for block in blocks:
        if block.type == "blockquote_open" and block.map:
            for i in range(*block.map):
                if marker := prefix.match(lines[2 * i], ends.get(i, 0)):
                    ends[i] = marker.end()
    starts = [0, *(m.end() for m in _NEWLINE.finditer(text))]
    # markdown_html 可能已遮蔽多行标签的续行前缀。按原文计层，避免重复消费比较符。
    lines = re.split(r"(\r\n?|\n)", view)
    ranges = []
    for i, end in ends.items():
        lines[2 * i] = " " * end + lines[2 * i][end:]
        ranges.append((starts[i], starts[i] + end))
    return "".join(lines), list(byte_ranges(text, ranges))


def exact_table_span(text: str, table: str) -> tuple[int, int] | None:
    """表在实际展示位置唯一出现时才允许替换或消解。"""
    spans = [match.span() for match in rendered_tables(text) if match[0] == table]
    return spans[0] if len(spans) == 1 else None


class _HTMLImages(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.images: list[tuple[int, int, int, str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = html_image_attributes(attrs)
        if tag == "img":
            src = values.get("src") or ""
            row, column = self.getpos()
            width = len(self.get_starttag_text() or "")
            self.images.append((row - 1, column, width, src, values.get("alt") or ""))


def _image_tokens(token: Token) -> Iterator[tuple[int, int, int, str, str]]:
    if token.type == "image":
        src = token.attrGet("src")
        if isinstance(src, str):
            width = token.meta["source_end"] - token.meta["source_start"]
            yield 0, 0, width, src, token.content
    elif token.type in ("html_inline", "html_block"):
        html = _HTMLImages()
        html.feed(token.content)
        html.close()
        yield from html.images


def _image_path(src: str) -> str:
    return unquote(src) if local_image_reference(src) else src


def _image_offsets(
    block: Token, starts: list[int],
) -> Iterator[tuple[int, int, str, str, Token]]:
    """给出 Markdown 块内的起止字符位置，行内节点与原生 HTML 走同一映射。"""
    for token in block.children or [block]:
        if token.type not in {"image", "html_inline", "html_block"}:
            continue
        start = token.meta.get("source_start", 0)
        row = bisect_right(starts, start) - 1
        for offset, column, width, src, alt in _image_tokens(token):
            first = (starts[row + offset] if offset else start) + column
            yield first, first + width, src, alt, token


_DEFINITION_LABEL = re.compile(r"\[(?:\\[\s\S]|[^\\\]])*+\](?=:)")


@dataclass(frozen=True)
class _ImageUse:
    """一次用图的原文位置与目标线索。多处引用可以共享定义，不能共享显隐。"""

    row: int | None
    start: int | None
    end: int | None
    src: str
    alt: str
    token: Token
    delimiter: int | None
    tag: str

    @property
    def label(self) -> str:
        return self.token.meta.get("label") or ""


class _SourceRows:
    """按解析器的行序核对原文后缀，跳过容器前缀，还原表格里的转义竖线。"""

    def __init__(self, text: str) -> None:
        self.text = text
        self.rows = _NEWLINE.split(text)
        self.starts = [0, *(m.end() for m in _NEWLINE.finditer(text))]
        self.cursor = 0

    def definitions(
        self, blocks: list[Token],
    ) -> Iterator[tuple[int, str, re.Match[str]]]:
        """标签从语法确定的列开始，原文还包含行首 BOM、容器前缀和 CRLF。"""
        for token in blocks:
            if token.type == "definition" and token.map:
                row = token.map[0]
                start = self.starts[row] + token.meta["column"]
                if row == 0 and self.text.startswith("\ufeff"):
                    start += 1
                match = _DEFINITION_LABEL.match(self.text, start)
                if match is None:
                    raise ValueError("无法定位插图引用定义")
                yield row, token.meta["id"], match

    def align(self, row: int, line: str, cell: bool, html: bool) -> int | None:
        if row >= len(self.rows) or not (fragment := line.strip()):
            return None
        if cell:
            fragment = fragment.replace("|", r"\|")
        start = self.starts[row]
        # markdown-it 在分块前把 NUL 等长替换为 U+FFFD。仅对齐视图做同样替换。
        source = self.rows[row].replace("\x00", "\ufffd")
        # HTML 块行只剥离左侧容器。相同文本也可能是前缀本身，例如引用内独占一行的 >。
        left = max(0, self.cursor - start)
        at = source.rfind(fragment, left) if html else source.find(fragment, left)
        if at < 0:
            return None
        self.cursor = start + at + len(fragment)
        return start + at - (len(line) - len(line.lstrip()))

    def positions(
        self, token: Token, cell: bool,
    ) -> tuple[list[int], Callable[[int], tuple[int | None, int | None]]]:
        lines = _NEWLINE.split(token.meta.get("source_content", token.content))
        starts = [0, *(m.end() for m in _NEWLINE.finditer(token.content))]
        # 空间上先出现的代码示例也消耗单元格，不能在更早的格子里找真实图片。
        first = token.map[0] if token.map else len(self.rows)
        html = token.type == "html_block"
        bases = [
            self.align(first + i, line, cell, html) for i, line in enumerate(lines)
        ]
        pipes = [i for i, ch in enumerate(token.content) if ch == "|"] if cell else []

        def locate(pos: int) -> tuple[int | None, int | None]:
            offset = bisect_right(starts, pos) - 1
            base = bases[offset]
            if base is None:
                return None, None
            return first + offset, base + pos - starts[offset] + bisect_left(pipes, pos)

        return starts, locate

    def images(self, blocks: list[Token]) -> Iterator[_ImageUse]:
        """阅读清单、精修核对和目标改写均从实际用图处回到原文。"""
        cell = False
        for block in blocks:
            if block.type in ("tr_open", "tr_close"):
                cell = block.type == "tr_open"
            if block.type not in ("inline", "html_block"):
                continue
            if not (cell or "![" in block.content or "<img" in block.content.lower()):
                continue
            starts, locate = self.positions(block, cell)
            for start, end, src, alt, token in _image_offsets(block, starts):
                row, left = locate(start)
                _, last = locate(end - 1)
                stop = last + 1 if last is not None else None
                delimiter = None
                tag = ""
                if token.type != "image":
                    tag = block.content[start:end]
                elif not token.meta.get("label"):
                    _, delimiter = locate(start + len("![") + len(alt))
                yield _ImageUse(row, left, stop, src, alt, token, delimiter, tag)


def _html_at_source_offsets(raw: str, content: str) -> str:
    """与前端 htmlAtSourceOffsets 一致，遮蔽续行容器标记，保留属性中的 > 和 CRLF。"""
    if "\n" not in content or ">" not in raw:
        return raw
    lines = re.split(r"(\r\n?|\n)", raw)
    for i, line in enumerate(content.split("\n")):
        if 2 * i >= len(lines):
            break
        source = lines[2 * i]
        suffix = line.lstrip(" \t")
        if source.endswith(suffix):
            lines[2 * i] = suffix.rjust(len(source))
    return "".join(lines)


def markdown_html(text: str, *, blocks: list[Token] | None = None) -> str:
    """仅保留 HTML 节点中的左尖括号，供 HTMLParser 按原文坐标追踪跨块隐藏范围。"""
    if "<" not in text:
        return text
    rows = _SourceRows(text)
    cell = False
    parts: list[str] = []
    cursor = 0

    def keep(start: int, end: int, content: str) -> None:
        nonlocal cursor
        raw = _html_at_source_offsets(text[start:end], content)
        parts.extend((text[cursor:start].replace("<", " "), raw))
        cursor = end

    for block in blocks if blocks is not None else _PARSER.parse(text):
        if block.type in ("tr_open", "tr_close"):
            cell = block.type == "tr_open"
        elif block.type == "html_block" and block.map:
            first, stop = block.map
            end = rows.starts[stop] if stop < len(rows.starts) else len(text)
            keep(rows.starts[first], end, block.content)
        elif block.type == "inline" and (cell or "<" in block.content):
            _, locate = rows.positions(block, cell)
            for token in block.children or ():
                if token.type == "html_inline":
                    _, start = locate(token.meta["source_start"])
                    _, last = locate(token.meta["source_end"] - 1)
                    if (start is not None and last is not None
                            and cursor <= start <= last):
                        keep(start, last + 1, token.content)
    parts.append(text[cursor:].replace("<", " "))
    return "".join(parts)


def _inline_literals(
    block: Token, escapes: bool, base: int = 0,
) -> Iterator[tuple[int, int]]:
    """子令牌的位置相对其解析输入。图片替代文字独立解析，逐层还原到行内块。"""
    for token in block.children or ():
        if token.type in ("code_inline", "math_inline") or (
            escapes and token.type == "text_special" and token.info == "escape"
        ):
            yield base + token.meta["source_start"], base + token.meta["source_end"]
        elif token.type == "image" and escapes:
            inner = base + token.meta["source_start"] + len("![")
            yield from _inline_literals(token, escapes, inner)


def _markdown_literals(
    text: str, html_blocks: bool, *, escapes: bool = False,
) -> Iterator[tuple[int, int]]:
    """清理时保护完整代码和数学块，行内字面量仅保护实际定界范围。"""
    rows = _SourceRows(text)
    cell = False
    parser = _TABLE_LITERALS if escapes else _PARSER
    for block in parser.parse(text):
        if block.type in ("tr_open", "tr_close"):
            cell = block.type == "tr_open"
        if not block.map:
            continue
        start, stop = block.map
        end = rows.starts[stop] if stop < len(rows.starts) else len(text)
        if block.type in ("code_block", "fence", "math_flow") or (
            html_blocks and block.type == "html_block"
        ):
            yield rows.starts[start], end
        elif block.type == "inline":
            literals = list(_inline_literals(block, escapes))
            if not literals:
                continue
            _, locate = rows.positions(block, cell)
            ranges = []
            for first, limit in literals:
                _, left = locate(first)
                _, right = locate(limit - 1)
                if left is None or right is None or left > right:
                    # 解析器消化了容器前缀等字符，无法定位时不从本块删字。
                    yield rows.starts[start], end
                    break
                ranges.append((left, right + 1))
            else:
                yield from ranges


_HTML_CODE = re.compile(r"<(?:pre|code)(?=[\s>/])|</(?:pre|code)[ \t\r\n\f]*>", re.I)


def html_example_ranges(
    text: str, *, tables: bool = True,
) -> Iterator[tuple[int, int]]:
    """跨空行的 HTML 代码和表格可能同时含有普通的 Markdown 令牌。"""
    cells = (m.span() for m in rendered_tables(text)) if tables else iter(())
    if _HTML_CODE.search(text):
        yield from merge(_html_spans(text, _HTML_CODE, ("pre", "code")), cells)
    else:
        yield from cells


def html_example_rows(text: str) -> set[int]:
    """只排除行首处于完整 HTML 示例内的块，保留带有行内代码的真实标题。"""
    return _example_rows(text, html_example_ranges(text))


def _example_rows(text: str, ranges: Iterable[tuple[int, int]]) -> set[int]:
    starts: list[int] = []
    rows: set[int] = set()
    for start, end in ranges:
        if not starts:
            starts = [0, *(m.end() for m in _NEWLINE.finditer(text))]
        rows.update(range(bisect_left(starts, start), bisect_left(starts, end)))
    return rows


def literal_ranges(
    text: str, *, tables: bool = False, html_blocks: bool = False,
) -> Iterator[tuple[int, int]]:
    """按原文顺序返回代码、公式及所需的 HTML 范围。交叠区间只保护一次。"""
    cursor = 0
    parts = html_example_ranges(text, tables=tables)
    for start, end in merge(_markdown_literals(text, html_blocks), parts):
        if end > cursor:
            yield max(cursor, start), end
            cursor = end


# 和实际复制使用同一组源引用，保护路径和定界符，保留可编辑的替代文字。
_CROP_PATH = r"(?P<raw>images/\d+\.(?P<ext>\w+))"
_MD_TARGET = r"(?P<target>(?:(?P<stem>[^/)\r\n<>]+)_OCR/)?" + _CROP_PATH + r")"
# 原文换行后仍有引用块前缀。这里只定位候选，实际目标由 Markdown 解析器核定。
_GAP = r"[ \t\f]*+(?:[\r\n][ \t\f>]*+)*+"
# Markdown 目标还会经 normalizeLink 去除边沿空白。尖括号之内也可能有空白。
_MD_GAP = _GAP + r"<?[^\S\r\n]*+"
_REFERENCE_START = r"\]:" + _MD_GAP
_DIRECT_START = r"\]\(" + _MD_GAP
_SRC = r"(?<![\w:-])src"
_ATTRIBUTE_START = (
    _SRC + _GAP + "=" + _GAP + r"""(?P<quote>["'])?"""
    + r"(?(quote)" + _GAP + ")"
)
_ATTRIBUTE = re.compile(_ATTRIBUTE_START, re.IGNORECASE)
_INLINE_CROP_START = re.compile(r"\]\(|" + _SRC, re.IGNORECASE)
_REFERENCE_IMAGE_RE = re.compile(_REFERENCE_START + _MD_TARGET + r">?(?=\s|$)")
_HTML_IMAGE_RE = re.compile(
    _ATTRIBUTE_START
    + r"(?P<target>(?:(?P<stem>(?:(?!(?P=quote))[^/<>\r\n])+)_OCR/)?"
    + _CROP_PATH + r")(?(quote)" + _GAP + r"(?P=quote)|(?=[\s/>]|$))", re.IGNORECASE,
)
_OCR_LINK_TARGET = re.compile(
    _DIRECT_START + _MD_TARGET + r">?(?=\s|\))\)?",
)
_IMAGE_PREFIX = re.compile(
    "(?:" + "|".join((_REFERENCE_START, _DIRECT_START, _ATTRIBUTE_START))
    + ")(?P<target>images/)", re.IGNORECASE,
)


def relative_image_targets(text: str, start: int = 0) -> Iterator[re.Match[str]]:
    """只标记目标前缀。向图注和引用标签内插入标记会破坏标签匹配。"""
    for match, _ in rendered_image_matches(text, start, prefix=True):
        yield match


def _reference_crops(text: str, start: int = 0) -> Iterator[re.Match[str]]:
    """目录名可含空格和方括号，只在真正的定义起点匹配，避免吞掉后续目标。"""
    if _REFERENCE_IMAGE_RE.search(text, start) is None:
        return
    for _, _, token in _SourceRows(text).definitions(_READING.parse(text)):
        pos = token.end() - 1
        if pos >= start and (match := _REFERENCE_IMAGE_RE.match(text, pos)):
            yield match


def _inline_crops(text: str, start: int) -> Iterator[re.Match[str]]:
    """未确认的材料中，各个起点独立试读，图注中的伪起点不能吃掉后续真目标。"""
    for token in _INLINE_CROP_START.finditer(text, start):
        pattern = _OCR_LINK_TARGET if token[0] == "](" else _HTML_IMAGE_RE
        if match := pattern.match(text, token.start()):
            yield match


def crop_candidates(
    text: str, start: int = 0, *, definitions: Iterable[re.Match[str]] | None = None,
) -> Iterator[re.Match[str]]:
    """仅供登记位置和核对尚未确认的请求。交付在已解析的定界符处匹配。"""
    if definitions is None:
        definitions = _reference_crops(text, start)
    return merge(_inline_crops(text, start), definitions, key=lambda m: m.start())


class PageProjection:
    """整篇语法在去页标的正文上判定。改写图片和隐私检查区间仍以原稿为准。"""

    def __init__(self, text: str, names: Collection[str]) -> None:
        self.starts: list[tuple[int, str]] = []
        self._cuts: list[int] = []
        self._shifts = [0]
        parts = []
        cursor = offset = 0
        for marker in iter_page_markers(text, names):
            parts.append(text[cursor:marker.start()])
            offset += marker.start() - cursor
            self.starts.append((offset, marker[1]))
            newline = _NEWLINE.match(text, marker.end())
            cursor = newline.end() if newline else marker.end()
            self._cuts.append(offset)
            self._shifts.append(cursor - offset)
        parts.append(text[cursor:])
        self.body = "".join(parts)

    def original(self, pos: int) -> int:
        return pos + self._shifts[bisect_right(self._cuts, pos)]


class PageSyntax:
    """在页与页之间延续仍吞入分页空行的块，避免把本页的闭合行当作起始行。"""

    def __init__(self) -> None:
        self._prefix = ""

    def advance(self, text: str) -> str:
        """沿用同一 Markdown 块解析器，只携带未闭合叶块的起始行。"""
        prefix = self._prefix
        source = prefix + text.removeprefix("\ufeff") + "\n\n"
        lines = markdown_lines(source, keepends=True)
        self._prefix = ""
        for token in reversed(_READING.parse(source)):
            if token.map and token.nesting == 0:
                if token.map[1] == len(lines):
                    self._prefix = lines[token.map[0]]
                break
        return prefix


@dataclass(frozen=True)
class CropTarget:
    match: re.Match[str]
    directory: str | None
    label: str
    start: int
    end: int
    left: int
    right: int


_CropKey = tuple[re.Pattern[str], str]
_CROP_OCCURRENCE = re.compile(_CROP_PATH, re.IGNORECASE)
_CropOwner = tuple[str, _CropKey | None]
_CONTINUED_PATH = re.compile(
    r"""(?:^|[\r\n])[ \t\f>]*+(?:=[ \t\f]*+)?[<"']?[^\S\r\n]*+""" + _MD_TARGET,
    re.IGNORECASE,
)


def _relative_key(match: re.Match[str]) -> _CropKey | None:
    """登记、精修校验和取图共用同一身份。带目录的图片不查相对位置。"""
    return (match.re, match["raw"]) if match["stem"] is None else None


def _crop_slots(text: str) -> dict[int, _CropKey | None]:
    """续行可能由前页的语法引入。先占位，只有原页登记的目标能提供裁图。"""
    slots: dict[int, _CropKey | None] = {
        m.start("raw"): None for m in _CONTINUED_PATH.finditer(text)
    }
    definitions = _REFERENCE_IMAGE_RE.finditer(text)
    for m in crop_candidates(text, definitions=definitions):
        slots[m.start("raw")] = _relative_key(m)
    return slots


def _crop_positions(view: PageProjection) -> dict[int, tuple[str, int]]:
    """页标可能在定义和目标之间。前页的语法不能增减后页的序号。"""
    positions: dict[int, tuple[str, int]] = {}
    starts = iter(view.starts)
    marker = next(starts, None)
    name = ""
    index = 0
    for start in sorted(_crop_slots(view.body)):
        while marker is not None and marker[0] <= start:
            name = marker[1]
            index = 0
            marker = next(starts, None)
        positions[start] = name, index
        index += 1
    return positions


def _image_bindings(
    text: str, names: Collection[str],
) -> list[tuple[str, int, str | _CropKey, bool]] | None:
    """逐次核对来源和可见性。定义位置只决定文件归属，不决定哪里能看到图。"""
    view = PageProjection(text, names)
    positions = _crop_positions(view)
    hidden = ReadingDocument(view.body).html.ranges if "<" in view.body else []
    bindings: list[tuple[str, int, str | _CropKey, bool]] = []
    for match, use in _image_target_uses(view.body):
        if use.start is None or use.end is None or use.start >= use.end:
            return None
        visible = not overlaps(hidden, use.start, use.end)
        key = _relative_key(match)
        if key is None:
            # 目录已经确定来源，但前页的引用仍有可能被后页同名定义接管。
            bindings.append(("", -1, match["target"], visible))
        else:
            name, index = positions[match.start("raw")]
            bindings.append((name, index, key, visible))
    return bindings


def preserves_crop_bindings(source: str, output: str, names: Collection[str]) -> bool:
    """同名裁图改用另一页的定义时，渲染出的相对路径仍然相同。"""
    if source == output or not any(
        _CROP_OCCURRENCE.search(t) for t in (source, output)
    ):
        return True
    expected = _image_bindings(source, names)
    return expected is not None and expected == _image_bindings(output, names)


class CrossPageCrops:
    """归并只按原页确定重叠归属，清洗后按目标序列核对。展示语义由整篇解析决定。"""

    def __init__(self) -> None:
        self._pages: dict[str, str] = {}
        self._sources: dict[str, list[tuple[int, _CropKey | None]]] = {}
        self._relative: set[_CropKey] = set()

    def register(self, body: str, directory: str, *names: str) -> None:
        self._pages.update((name, directory) for name in names)
        sources: list[tuple[int, _CropKey | None]] = []
        self._sources[directory] = sources
        if "images/" not in body.lower():
            return
        rows = _SourceRows(body)
        for start, key in sorted(_crop_slots(body).items()):
            row = bisect_right(rows.starts, start) - 1
            sources.append((row, key))
            if key is not None:
                self._relative.add(key)

    def _retained(
        self, overlaps: Mapping[str, int],
    ) -> dict[str, list[_CropOwner]]:
        """只有归并确认的重叠前缀才沿用前页尾部的来源，连续重叠时逐页传递。"""
        result: dict[str, list[_CropOwner]] = {}
        previous: list[_CropOwner] = []
        for directory, sources in self._sources.items():
            count = overlaps.get(directory, 0)
            shared = bisect_left(sources, count, key=lambda entry: entry[0])
            if shared > len(previous):
                raise ValueError("无法确定重叠插图的来源行")
            retained = previous[-shared:] if shared else []
            previous = retained + [(directory, key) for _, key in sources[shared:]]
            result[directory] = previous
        return result

    def matches(
        self, text: str, page_names: Collection[str] = (),
        *, overlaps: Mapping[str, int] | None = None,
    ) -> Iterator[CropTarget]:
        """按成稿实际用图筛选，在原文位置核对定义键和目标，普通链接不参与。"""
        view = PageProjection(text, page_names or self._pages.keys())
        positions = _crop_positions(view) if self._relative else {}
        owners = self._retained(overlaps or {}) if self._relative else {}
        for match, label in rendered_image_matches(view.body):
            start, end = match.span("target")
            directory = None
            key = _relative_key(match)
            if key is not None and key in self._relative:
                name, index = positions[match.start("raw")]
                sources = owners.get(self._pages.get(name, ""), [])
                if index >= len(sources) or sources[index][1] != key:
                    raise ValueError("无法确定跨页插图的来源行")
                directory = sources[index][0]
            yield CropTarget(
                match, directory, label,
                view.original(start), view.original(end - 1) + 1,
                view.original(match.start()), view.original(match.end() - 1) + 1,
            )

    def qualify(self, text: str, overlaps: Mapping[str, int]) -> str:
        """没有外部来源登记表的独立归并，返回时补全用到的定义目录。"""
        if not self._relative:
            return text
        parts: list[str] = []
        used = set()
        cursor = 0
        for target in self.matches(text, overlaps=overlaps):
            if target.directory is not None:
                if target.label:
                    used.add(target.label)
                parts.extend((text[cursor:target.start], target.directory + "/"))
                cursor = target.start
        parts.append(text[cursor:])
        result = "".join(parts)
        if not used:
            return result
        # 旧渲染调用只收到字符串，无法辨认结构内部的页标。若页标使示例里的
        # 同名定义生效，给真正使用的定义和引用换名，保留示例和页标原文。
        view = PageProjection(result, self._pages.keys())
        legacy = PageProjection(result, ())
        if view.body == legacy.body:
            return result
        labels = PageImageLabels()
        labels.reserve(legacy.body, used)
        return labels.bind(result, view=view)


class PageImageLabels:
    """按篇登记引用定义。单页里已绑定的裁图不能被前页同名定义覆盖。"""

    def __init__(self) -> None:
        self._targets: dict[str, tuple[str, str]] = {}

    def _new_label(self, label: str, href: str, defined: Collection[str]) -> str:
        """只在同一成稿内区分图片，生成可重复的名称供批量和流式归并共用。"""
        digest = hashlib.sha256(href.encode()).hexdigest()[:16].upper()
        number = len(self._targets)
        while True:
            prefix = f"DR-IMG-{digest}-{number}"
            # 标签可跨行，优先仅加前缀。接近 CommonMark 的字符上限才改用短名。
            alias = f"{prefix} {label}"
            if len(alias) > 999:
                alias = prefix
            if alias not in self._targets and alias not in defined:
                return alias
            number += 1

    def reserve(self, text: str, labels: set[str]) -> None:
        """登记另一种页标视图中已生效的同名定义，只处理成稿实际使用的图片。"""
        env: dict[str, object] = {}
        _READING.parse(text, env)
        definitions = env.get("references")
        if isinstance(definitions, dict):
            for label in labels.intersection(definitions):
                ref = definitions[label]
                self._targets[label] = ref["href"], ref["title"]

    def bind(self, text: str, *, view: PageProjection | None = None) -> str:
        # 每次绑定的输入都是独立页面。插入页标、拼接页面后就失去了这个边界。
        original = text if view else text.removeprefix("\ufeff")
        text = view.body if view else original
        if "]:" not in text:
            return original
        env: dict[str, object] = {}
        blocks = _READING.parse(text, env)
        definitions = env.get("references")
        if not isinstance(definitions, dict):
            return original
        # 本页没有使用者的定义可能是跨页引用的唯一目标。前页独立解析时
        # 登记的同名定义仍可能在整稿的围栏内，不能抢先把后页目标改名。
        identifiers = {label: label for label in definitions}
        used = {label for block in blocks if block.type == "inline"
                for _, _, label in self._references(block, identifiers)}
        aliases: dict[str, str] = {}
        for label, ref in definitions.items():
            target = ref["href"], ref["title"]
            prior = self._targets.setdefault(label, target)
            if label not in used or prior == target or not any(
                local_image_reference(unquote(href), include_ocr=True)
                for href in (prior[0], target[0])
            ):
                continue
            alias = self._new_label(label, target[0], definitions)
            aliases[label] = alias
            self._targets[alias] = target
        if not aliases:
            return original

        rows = _SourceRows(text)
        edits: list[tuple[int, int, str]] = []
        labels = {row: match for row, _, match in rows.definitions(blocks)}
        for label, alias in aliases.items():
            row = definitions[label]["map"][0]
            match = labels[row]
            edits.append((match.start(), match.end(), self._renamed(match[0], alias)))
        edits.extend(self._usage_edits(text, blocks, rows, aliases))
        parts: list[str] = []
        cursor = 0
        for start, stop, replacement in sorted(edits):
            if view:
                start, stop = view.original(start), view.original(stop - 1) + 1
            parts.extend((original[cursor:start], replacement))
            cursor = stop
        parts.append(original[cursor:])
        return "".join(parts)

    @staticmethod
    def _renamed(raw: str, alias: str, *, cell: bool = False) -> str:
        """保留原有多行标签的换行与容器。快捷和折叠引用需显式补上新标签。"""
        if len(raw) > 2 and " " in alias:
            return f"[{alias.partition(' ')[0]} {raw[1:]}"
        if cell:
            alias = alias.replace("|", r"\|")
        return f"[{alias}]"

    def _usage_edits(
        self, text: str, blocks: list[Token], rows: _SourceRows,
        aliases: dict[str, str],
    ) -> Iterator[tuple[int, int, str]]:
        """按解析器定位到实际引用；行内代码、围栏和同名普通文字均不改写。"""
        cell = False
        for block in blocks:
            if block.type in ("tr_open", "tr_close"):
                cell = block.type == "tr_open"
            elif block.type == "inline":
                _, locate = rows.positions(block, cell)
                for start, stop, alias in self._references(block, aliases):
                    _, left = locate(start - 1)
                    _, right = locate(stop - 1)
                    if (left is None or right is None
                            or text[left] != "]" or text[right] != "]"):
                        raise ValueError("无法定位本页插图引用")
                    raw = text[left + 1:right + 1]
                    yield left + 1, right + 1, self._renamed(raw, alias, cell=cell)

    def _references(
        self, block: Token, aliases: dict[str, str], base: int = 0,
    ) -> Iterator[tuple[int, int, str]]:
        """保留链接文字和图注，完整、折叠和快捷引用均只替换末尾的标签。"""
        link_alias = None
        for token in block.children or ():
            label = token.meta.get("label", "")
            if token.type == "link_open":
                link_alias = aliases.get(label)
            elif token.type == "link_close" and link_alias:
                start = base + token.meta["source_start"]
                yield start, base + token.meta["source_end"], link_alias
                link_alias = None
            elif token.type == "image":
                # 图注的行内令牌以 ![ 后的第一个字符为原点。
                inner = base + token.meta["source_start"] + len("![")
                yield from self._references(token, aliases, inner)
                if label in aliases:
                    start = inner + len(token.content) + 1
                    yield start, base + token.meta["source_end"], aliases[label]


@dataclass(frozen=True)
class ReadingImage:
    start: int
    end: int
    path: str
    display_alt: str
    visible: bool


class _Caption(HiddenHTML):
    def __init__(self, text: str) -> None:
        self.parts: list[str] = []
        super().__init__(text, convert_charrefs=True)

    def handle_data(self, data: str) -> None:
        super().handle_data(data)
        if not self.hidden:
            self.parts.append(data)


def _alt_text(token: Token) -> str:
    """仅 HTML 节点能改变可见性。转义、实体、行内代码里的标签是字面量。"""
    children = token.children or ()
    markup = any(child.type == "html_inline" for child in children)
    parts = []
    for child in children:
        if child.type == "html_inline":
            parts.append(child.content)
            continue
        if markup and child.nesting:
            # 图注不继承正文的格式，但其内部仍可能有原生与生成的同名开闭事件。
            parts.append(f"<{'/' if child.nesting < 0 else ''}{child.tag}>")
            continue
        value = child.content
        if child.type == "image":
            value = _alt_text(child)
        elif child.type in ("softbreak", "hardbreak"):
            value = "\n"
        parts.append(escape(value, quote=False) if markup else value)
    text = "".join(parts)
    return "".join(_Caption(text).parts) if markup else text


def _record_image(
    renderer: RendererHTML, tokens: Sequence[Token], idx: int,
    options: OptionsDict, env: EnvType,
) -> str:
    """默认渲染器省略代码和公式。精修与来源计数采用阅读清单的图注语义。"""
    token = tokens[idx]
    image = token.copy(attrs={**token.attrs, "alt": _alt_text(token)})
    return renderer.renderToken([image], 0, options, env)


_PARSER.add_render_rule("image", _record_image)


class RecordText(HTMLScope):
    """按完整渲染事件读取章节和正文。表内文字不能冒充独立段落。"""

    headings = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    @property
    def in_table_record(self) -> bool:
        return self.is_open("table") and (
            self.is_open("caption")
            or (self.is_open("tr") and (self.is_open("td") or self.is_open("th")))
        )

    def opened(self, tag: str, attrs: list[tuple[str, str | None]], /) -> None:
        if tag in self.headings or tag == "p":
            self.parts.clear()
        elif tag == "br":
            self._text(" ")
        elif tag == "img" and any(self.is_open(h) for h in self.headings):
            self._text(html_image_attributes(attrs).get("alt") or "")

    def hidden_tag(self, tag: str, attributes: dict[str, str | None]) -> bool:
        return (
            tag in {"iframe", "textarea"} or super().hidden_tag(tag, attributes)
            or (tag == "details" and "open" not in attributes)
        )

    def handle_data(self, data: str) -> None:
        super().handle_data(data)
        self._text(data)

    def _text(self, data: str) -> None:
        if not self.hidden and not self.in_table_record:
            self.parts.append(data)

    def text(self) -> str:
        return " ".join("".join(self.parts).split())


class MarkdownDocument:
    """每份原稿拥有自己的定义环境和令牌。各投影不得从已解码文字重猜语法。"""

    def __init__(
        self, text: str, *, projection_of: MarkdownDocument | None = None,
    ) -> None:
        self.text = text
        self.env: EnvType = {}
        if projection_of is not None and not projection_of.env:
            projected = self._project_blocks(projection_of)
            if projected is not None:
                self.blocks = projected
                return
        self.blocks = _READING.parse(text, self.env)

    def _project_blocks(self, original: MarkdownDocument) -> list[Token] | None:
        """去页标后重判所有块。只有相同空环境、相同行内输入序列可承接只读子节点。"""
        env: EnvType = {}
        blocks = _PROJECT_BLOCKS.parse(self.text, env)
        if env:
            return None
        before = iter(b for b in original.blocks if b.type == "inline")
        for current in blocks:
            if current.type != "inline":
                continue
            previous = next(before, None)
            if (previous is None or current.content != previous.content
                    or current.meta != previous.meta or current.children):
                return None
            # markdown-it 的行内位置相对于 content。行号和外层结构只用本次解析。
            if previous.children:
                current.children = [_copy_inline(child) for child in previous.children]
        return blocks if next(before, None) is None else None

    @staticmethod
    def may_have_task(text: str) -> bool:
        """仅供跳过无关文档。真实状态由列表项首段决定。"""
        return _TASK.search(text) is not None

    def _render(self, blocks: list[Token]) -> str:
        return cast(str, _PARSER.renderer.render(blocks, _PARSER.options, self.env))

    def records(self) -> Iterator[tuple[bool | None, str]]:
        """任务框与它所在的首段一起传递。字面文本、实体及原生标签不能伪造任务状态。"""
        pending: list[Token] = []
        for block in self.blocks:
            if block.type == "definition":
                continue
            if "checked" not in block.meta:
                pending.append(block)
                continue
            if pending:
                yield None, self._render(pending)
                pending.clear()
            yield block.meta["checked"], self._render([block])
        if pending:
            yield None, self._render(pending)

    def render(self, block: Token | None = None) -> str:
        """整篇或单个原节点按同一语法投影，保留跨段引用和图片的可见替代文字。"""
        nodes = self.blocks if block is None else [block]
        return self._render([b for b in nodes if b.type != "definition"])

    def independent_lines(self) -> Iterator[tuple[str, str]]:
        """行内输入与独立行完全一致时，沿用无定义环境的渲染。跨行只承接行内闭合的强调。"""
        if self.env:
            return
        for block in self.blocks:
            if block.type != "inline" or block.meta:
                continue
            raw = block.content
            if "\n" not in raw:
                if _same_inline_input(raw) and any(c in raw for c in "*_~`[<&\\"):
                    yield raw, _rendered_text(self.render(block))
            elif "**" in raw:
                yield from _emphasis_lines(block)

    def visible_headings(self) -> Iterator[tuple[int, int, str]]:
        """标题须在原有活动格式内读完。仅查看开启标签无法区分可见前后缀。"""
        if not any(b.type == "heading_open" for b in self.blocks):
            return
        examples = html_example_rows(self.text)
        parser = RecordText()
        for index, token in enumerate(self.blocks):
            parser.feed(self.render(token))
            if not index or token.type != "inline":
                continue
            opening = self.blocks[index - 1]
            if (opening.type == "heading_open" and opening.map
                    and opening.map[0] not in examples and not parser.is_open("table")
                    and (title := parser.text())):
                yield opening.map[0], int(opening.tag[1:]), title
        parser.close()


def _copy_inline(token: Token) -> Token:
    """仅复用字符串、位置等原子值，不让两个语法视图共享可写容器。"""
    return token.copy(
        attrs=token.attrs.copy(), meta=token.meta.copy(),
        map=token.map.copy() if token.map is not None else None,
        children=([_copy_inline(c) for c in token.children]
                  if token.children is not None else None),
    )


def _emphasis_lines(block: Token) -> Iterator[tuple[str, str]]:
    """只读纯文字、双星号和软换行。保留无法原样拼回或存在跨行定界的行给独立解析。"""
    if any(c in block.content for c in "_~`[<&\\$"):
        return
    raw: list[str] = []
    visible: list[str] = []
    depth = 0
    lines = []
    for child in block.children or ():
        if child.type == "text" and "*" not in child.content:
            raw.append(child.content)
            visible.append(child.content)
        elif child.type in {"strong_open", "strong_close"} and child.markup == "**":
            raw.append(child.markup)
            depth += child.nesting
        elif child.type == "softbreak" and depth == 0:
            lines.append(("".join(raw), "".join(visible)))
            raw.clear()
            visible.clear()
        else:
            return
    lines.append(("".join(raw), "".join(visible)))
    if not depth and "\n".join(line for line, _ in lines) == block.content:
        yield from ((line, text) for line, text in lines if _same_inline_input(line))


DocumentReader = Callable[[str], MarkdownDocument]


def _body_runs(block: Token) -> Iterator[tuple[int, int]]:
    """只在两处图片或标签之间有正文令牌时保留该段。字面标点仍是正文。"""
    if block.type == "html_block":
        # HTML 的标签由整篇解析排除。这里只登记实际行内容，不能包含引用或列表前缀。
        for match in re.finditer(r"\S[^\n]*", block.content):
            yield match.start(), match.start() + len(match[0].rstrip())
        return
    start = 0
    content = False
    for token in block.children or ():
        if (token.type in {"image", "html_inline", "link_close"}
                and "source_start" in token.meta):
            end = token.meta["source_start"]
            if content and start < end:
                yield start, end
            start = token.meta["source_end"]
            content = False
        elif (token.type in {"text", "code_inline", "math_inline"}
              and token.content.strip()):
            content = True
    if content and start < len(block.content):
        yield start, len(block.content)


def _inline_tags(
    block: Token, rows: _SourceRows, *, cell: bool,
) -> Iterator[GeneratedTag]:
    _, locate = rows.positions(block, cell)
    _, start = locate(0)
    _, last = locate(len(block.content) - 1)
    if cell and start is not None and last is not None:
        yield GeneratedTag(start, "td")
    for child in block.children or ():
        if not child.nesting or "edge" not in child.meta:
            continue
        _, at = locate(child.meta["edge"])
        if at is not None:
            closing = child.nesting < 0
            yield GeneratedTag(at + int(closing), child.tag, closing, inline=True)
    if cell and start is not None and last is not None:
        yield GeneratedTag(last + 1, "td", closing=True)


def _generated_tags(
    blocks: list[Token], rows: _SourceRows,
) -> Iterator[GeneratedTag]:
    """块和行内标签仅产生事件。代码、图注、转义和未配对标记没有外层事件。"""
    ends: list[GeneratedTag] = []
    cell = False
    for block in blocks:
        if block.hidden:
            continue
        if block.tag in ("td", "th"):
            cell = block.nesting == 1
        elif block.type == "inline" and block.content:
            yield from _inline_tags(block, rows, cell=cell)
        elif block.nesting == -1:
            yield ends.pop()
        elif block.map and block.nesting == 1:
            first, end = block.map
            stop = rows.starts[end - 1] + len(rows.rows[end - 1])
            ends.append(GeneratedTag(stop, block.tag, closing=True))
            yield GeneratedTag(rows.starts[first], block.tag)
        elif block.map and block.type in {"fence", "code_block", "math_flow", "hr"}:
            start = rows.starts[block.map[0]]
            tag = "hr" if block.type == "hr" else "pre"
            yield GeneratedTag(start, tag)
            yield GeneratedTag(start, tag, closing=True)


class ReadingDocument(MarkdownDocument):
    """一次整篇解析。先判定图片所在的语法范围和可见性，再由调用方选择附件或占位。"""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        rows = _SourceRows(text)
        html = markdown_html(text, blocks=self.blocks)
        self.html = HiddenHTML(
            html, generated=_generated_tags(self.blocks, rows) if "<" in html else (),
        )
        self.hidden = self.html.ranges.copy()
        for token in self.blocks:
            if token.type == "definition" and token.map:
                first, end = token.map
                stop = rows.starts[end - 1] + len(rows.rows[end - 1])
                self.hidden.append((rows.starts[first], stop))

    def markup(self) -> tuple[dict[int, list[ReadingImage]], list[tuple[int, int]]]:
        """隐藏图片仍占用同一行的锚点顺序。"""
        result: dict[int, list[ReadingImage]] = {}
        for line, image, _ in self.images():
            if line is not None and image is not None:
                result.setdefault(line, []).append(image)
        return result, list(byte_ranges(self.text, self.hidden))

    def body_ranges(self) -> list[tuple[int, int]]:
        """正文候选的原文字节区间。可见性和图片仍按各自位置裁剪。"""
        rows = _SourceRows(self.text)
        spans: list[tuple[int, int]] = []
        cell = False
        for block in self.blocks:
            if block.type in ("tr_open", "tr_close"):
                cell = block.type == "tr_open"
            elif block.type in ("code_block", "fence", "math_flow") and block.map:
                first, end = block.map
                # 令牌正文不含围栏和容器前缀，未闭合时仍包括最后一行。
                first += int(block.type != "code_block")
                for line, content in enumerate(block.content.split("\n"), first):
                    if line < end and content.strip():
                        line_start = rows.starts[line]
                        spans.append((line_start, line_start + len(rows.rows[line])))
            elif block.type in ("inline", "html_block"):
                _, locate = rows.positions(block, cell)
                for start, end in _body_runs(block):
                    _, left = locate(start)
                    _, right = locate(end - 1)
                    if left is not None and right is not None and left <= right:
                        spans.append((left, right + 1))
        return list(byte_ranges(self.text, spans))

    def non_body(self) -> list[tuple[int, int]]:
        """可见正文不含定义、隐藏子树、HTML 标记和链接目标。图片另投影为图注。"""
        spans = self.hidden + self.html.tags
        spans.extend(self.destinations())
        if self.text.startswith("\ufeff"):
            spans.append((0, 1))
        return list(byte_ranges(self.text, spans))

    def destinations(self) -> Iterator[tuple[int, int]]:
        """复用实际行内链接的目标和标题范围，代码、公式和 HTML 示例不再按链接重解析。"""
        rows = _SourceRows(self.text)
        cell = False
        for block in self.blocks:
            if block.type in ("tr_open", "tr_close"):
                cell = block.type == "tr_open"
            elif block.type == "inline":
                _, locate = rows.positions(block, cell)
                for token in block.children or ():
                    if token.type != "link_close" or "source_start" not in token.meta:
                        continue
                    start, end = token.meta["source_start"], token.meta["source_end"]
                    if start < end:
                        _, left = locate(start)
                        _, right = locate(end - 1)
                        if left is not None and right is not None:
                            yield left, right + 1

    def images(self) -> Iterator[tuple[int | None, ReadingImage | None, str]]:
        """行号从一开始。不可定位的图片保留清单失败原因，不凭名称猜位置。"""
        cursor = byte = 0
        occurrences = placed_images(self.text, blocks=self.blocks, for_reading=True)
        for row, start, end, path, caption in occurrences:
            if (row is None or start is None or end is None
                    or not cursor <= start < end <= len(self.text)):
                yield None, None, path
                continue
            left = byte + len(self.text[cursor:start].encode())
            byte = left + len(self.text[start:end].encode())
            cursor = end
            visible = not overlaps(self.html.ranges, start, end)
            yield row + 1, ReadingImage(left, byte, path, caption, visible), path


def reading_markup(
    text: str,
) -> tuple[dict[int, list[ReadingImage]], list[tuple[int, int]]]:
    """按原文 UTF-8 字节对齐同一行的附件锚点。隐藏图片仍占用自己的顺序。"""
    return ReadingDocument(text).markup()


def placed_images(
    text: str, env: dict[str, object] | None = None,
    *, for_reading: bool = False, blocks: list[Token] | None = None,
) -> Iterator[tuple[int | None, int | None, int | None, str, str]]:
    """导出只取有目标的图片并保留源码。阅读清单也隔离空目标的图注，只取可见文字。"""
    if blocks is None:
        blocks = _PARSER.parse(text, env)
    for use in _SourceRows(text).images(blocks):
        if not for_reading and not use.src:
            continue
        alt = use.alt
        if for_reading and use.token.type == "image":
            alt = _alt_text(use.token)
        yield use.row, use.start, use.end, _image_path(use.src), alt


class ExportDocument:
    """成稿的块、表与用图共用当前原文。定位用的标记副本不参与正文解析。"""

    def __init__(self, text: str) -> None:
        self.text = text
        self.tables = tuple(rendered_tables(text))
        self._blocks = _PARSER.parse(text)

    def images(self) -> Iterator[tuple[int | None, int | None, int | None, str, str]]:
        return placed_images(self.text, blocks=self._blocks)

    def blocks(self, kinds: Collection[str]) -> Iterator[tuple[int, int, Token]]:
        """表格和 HTML 代码示例里的标题、围栏等归属外层原文。"""
        examples = _example_rows(self.text, merge(
            html_example_ranges(self.text, tables=False),
            (m.span() for m in self.tables),
        ))
        for start, end, token in _block_ranges(self.text, self._blocks, kinds):
            if token.map and token.map[0] not in examples:
                yield start, end, token


def image_locations(
    text: str, env: dict[str, object] | None = None,
) -> Iterator[tuple[int | None, int | None, str, str]]:
    """按原文顺序返回能核实的零基行号、字符起点和图片引用。"""
    for row, start, _, src, alt in placed_images(text, env):
        yield row, start, src, alt


def image_spans(
    text: str, env: dict[str, object] | None = None,
) -> Iterator[tuple[int, int, str]]:
    """仅导出已从解析节点两端映射回原文的完整区间。"""
    for _, start, end, src, _ in placed_images(text, env):
        if start is not None and end is not None and end > start:
            yield start, end, src


def image_references(
    text: str, env: dict[str, object] | None = None,
) -> Iterator[tuple[int | None, str, str]]:
    """保留引用定义解析结果、替代文字和可核实的原文行。"""
    for row, _, src, alt in image_locations(text, env):
        yield row, src, alt


def rendered_images(text: str) -> Iterator[tuple[int | None, str]]:
    """按阅读序返回实际图片和本地路径。找不到对应原文行时只保留关联。"""
    if "images/" not in text and "&" not in text:
        return
    for index, src, _ in image_references(text):
        if local_image_reference(src):
            yield index, src


def local_image_reference(src: str, *, include_ocr: bool = False) -> bool:
    """判断是否指向成稿插图或待绑定的单页 OCR 裁图。"""
    return src.startswith("images/") or (
        include_ocr and re.fullmatch(r"[^/\\]+_OCR/images/[^/\\]+", src) is not None
    )


def _html_source_start(raw: str, tag: str) -> int | None:
    """HTMLParser 不提供属性坐标。只在已识别的图片标签内定位首个 src。"""
    marker = uuid4().hex

    def mark(attr: re.Match[str]) -> str:
        return f"{attr[0]}{marker}{attr.start()}/"

    html = _HTMLImages()
    html.feed(_ATTRIBUTE.sub(mark, _html_at_source_offsets(raw, tag)))
    html.close()
    if html.images:
        src = html.images[0][3]
        if src.startswith(marker):
            return int(src[len(marker):].partition("/")[0])
    return None


def _image_source(
    text: str, use: _ImageUse, definitions: dict[str, int],
) -> tuple[int, re.Pattern[str]] | None:
    """按用图方式定位直接目标、首个生效定义或 HTML 来源属性。"""
    if use.label:
        return definitions[use.label], _REFERENCE_IMAGE_RE
    if use.delimiter is not None:
        return use.delimiter, _OCR_LINK_TARGET
    if use.tag and use.start is not None and use.end is not None:
        pos = _html_source_start(text[use.start:use.end], use.tag)
        if pos is not None:
            return use.start + pos, _HTML_IMAGE_RE
    return None


def _image_target_uses(
    text: str, start: int = 0, *, prefix: bool = False,
) -> Iterator[tuple[re.Match[str], _ImageUse]]:
    """先在原文上解析，再把每次用图关联到直接目标或首个生效定义。"""
    if "images/" not in text[start:].lower():
        return
    rows = _SourceRows(text)
    blocks = _READING.parse(text)
    definitions: dict[str, int] = {}
    for _, label, raw in rows.definitions(blocks):
        definitions.setdefault(label, raw.end() - 1)
    for use in rows.images(blocks):
        source = _image_source(text, use, definitions)
        if source is None:
            continue
        pos, syntax = source
        pattern = _IMAGE_PREFIX if prefix else syntax
        if pos < start or not (target := pattern.match(text, pos)):
            continue
        value = target["target"]
        if prefix:
            if use.src.startswith(value):
                yield target, use
        elif use.src == value or (
            syntax is not _HTML_IMAGE_RE and unquote(use.src) == value
        ):
            yield target, use


def rendered_image_matches(
    text: str, start: int = 0, *, prefix: bool = False,
) -> Iterator[tuple[re.Match[str], str]]:
    """改写按目标的原文顺序执行，多次引用同一定义也只改写一次。"""
    used = {m.start(): (m, use.label)
            for m, use in _image_target_uses(text, start, prefix=prefix)}
    for pos in sorted(used):
        yield used[pos]
