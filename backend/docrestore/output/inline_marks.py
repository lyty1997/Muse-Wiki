# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: Apache-2.0

"""在 markdown-it 令牌上按阅读器的 GFM 规则配对行内标记。

保留原分词器对代码、转义、链接及原文位置的判定。单、双波浪线须在寻找起点时就
区分宽度。markdown-it-py 4.2 默认在配对后才比较宽度，此时正确起点可能已被消耗。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from unicodedata import category

from markdown_it import MarkdownIt
from markdown_it.rules_inline import StateInline, emphasis, strikethrough
from markdown_it.rules_inline.state_inline import Delimiter

from docrestore.output.inline_links import literal_links, web_link

_Rule = Callable[[StateInline, bool], bool]
_LABEL = "docrestore_image_label"
_ORDER = "docrestore_inline_order"


@dataclass(slots=True)
class _Order:
    """同一次行内分词共享注册次序。标签内的配对仍限定在标签本身。"""

    strike_first: bool | None = None
    open_labels: int = 0


def _order(state: StateInline) -> _Order:
    order = state.env.get(_ORDER)
    if not isinstance(order, _Order):
        order = _Order()
        # 顶层环境还要解析后续段落和表格。仅在当前 StateInline 上保存副本。
        state.env = {**state.env, _ORDER: order}
    return order


def in_label(rule: _Rule) -> _Rule:
    """图片说明由嵌套解析器消费。只向这次调用传递标签上下文，不污染同篇后文。"""
    def parse(state: StateInline, silent: bool) -> bool:
        if silent or not state.src.startswith("![", state.pos):
            return rule(state, silent)
        _order(state)
        original = state.env
        state.env = {**original, _LABEL: True}
        try:
            return rule(state, silent)
        finally:
            state.env = original

    return parse


def _edge(char: str) -> int:
    """与 micromark 一样检查相邻 UTF-16 单元。代理项本身不是标点或符号。"""
    if not char or char in "\t\n\v\f\r\ufeff" or category(char).startswith("Z"):
        return 1
    return 2 if ord(char) <= 0xFFFF and category(char)[0] in "PS" else 0


def _flanking(rule: _Rule) -> _Rule:
    def tokenize(state: StateInline, silent: bool) -> bool:
        start, first = state.pos, len(state.delimiters)
        if not rule(state, silent):
            return False
        if first == len(state.delimiters):
            return True
        marker = state.src[start]
        order = _order(state)
        if order.strike_first is None:
            order.strike_first = marker == "~"
        previous = state.src[start - 1] if start else ""
        following = state.src[state.pos] if state.pos < state.posMax else ""
        left, right = _edge(previous), _edge(following)
        # 强调可紧贴其他格式标记。删除线只按相邻字符类别判定。
        marks = {"*", "_", "~"} if marker != "~" else set()
        opens = not right or (right == 2 and bool(left)) or following in marks
        closes = not left or (left == 2 and bool(right)) or previous in marks
        for offset, delim in enumerate(state.delimiters[first:]):
            # 在配对和合并前记录定界符在本次行内输入中的位置。双波浪只生成一个令牌。
            state.tokens[delim.token].meta["delimiter"] = start + offset
            delim.open = opens and (marker != "_" or bool(left) or not closes)
            delim.close = closes and (marker != "_" or bool(right) or not opens)
        return True

    return tokenize


@dataclass(slots=True)
class _Run:
    """同一串标记在定界符数组中的剩余范围。双波浪线只占一个令牌。"""

    start: int
    end: int
    marker: str
    opens: bool
    closes: bool

    @property
    def key(self) -> tuple[str, int, bool]:
        # 强调的三倍数规则按消耗后的剩余长度判定。波浪线按原宽度区分。
        remainder = 0 if self.marker.startswith("~") else (self.end - self.start) % 3
        return self.marker, remainder, self.closes


def _runs(state: StateInline, delimiters: list[Delimiter]) -> Iterator[_Run]:
    index = 0
    while index < len(delimiters):
        delim = delimiters[index]
        end = index + (delim.length or 1)
        marker = state.tokens[delim.token].content
        yield _Run(index, end, marker, delim.open, delim.close)
        index = end


def _pair(runs: list[_Run], delimiters: list[Delimiter]) -> None:
    """每类最多六个栈。只取最近的合法起点，配对后不能再从内部跨出。"""
    pending: dict[tuple[str, int, bool], list[_Run]] = {}
    for end in runs:
        while end.closes and end.start < end.end:
            marker, remainder, _ = end.key
            choices = [
                stack[-1] for (tag, mod, closes), stack in pending.items()
                if stack and tag == marker
                and not (remainder and (end.opens or closes)
                         and (mod + remainder) % 3 == 0)
            ]
            if not choices:
                break
            start = max(choices, key=lambda run: run.start)
            for stack in pending.values():
                while stack and stack[-1].start >= start.start:
                    stack.pop()
            width = min(2, start.end - start.start, end.end - end.start)
            for _ in range(width):
                start.end -= 1
                delimiters[start.end].end = end.start
                end.start += 1
            if start.start < start.end:
                pending.setdefault(start.key, []).append(start)
        if end.opens and end.start < end.end:
            pending.setdefault(end.key, []).append(end)


def _balance(
    state: StateInline, delimiters: list[Delimiter], *, strike_first: bool,
) -> None:
    if not delimiters:
        return
    primary, secondary = [], []
    for run in _runs(state, delimiters):
        if run.marker.startswith("~") == strike_first:
            primary.append(run)
        else:
            secondary.append(run)
    _pair(primary, delimiters)
    if not secondary:
        return
    # 第二种语法只能在同一父节点内配对。用结束位置标识父节点，避免深层递归。
    scopes: dict[int, list[_Run]] = {}
    ends = [len(delimiters)]
    cursor = 0
    for run in secondary:
        while cursor < run.start:
            if cursor == ends[-1]:
                ends.pop()
            if delimiters[cursor].end >= 0:
                ends.append(delimiters[cursor].end)
            cursor += 1
        scopes.setdefault(ends[-1], []).append(run)
    for group in scopes.values():
        _pair(group, delimiters)


def _balance_pairs(state: StateInline) -> None:
    # 顶层按分词遇到的首种语法解析，包括此前已在标签内消费的标记。
    # 链接与图片标签内部按 GFM insideSpan 的顺序。
    if state.delimiters:
        first = bool(state.env.get(_LABEL) or _order(state).strike_first)
        _balance(state, state.delimiters, strike_first=first)
    for meta in state.tokens_meta:
        if meta and "delimiters" in meta:
            _balance(state, meta["delimiters"], strike_first=True)


def _mark_boundaries(state: StateInline) -> None:
    """配对后才有标签身份。与 GFM 一样用 del，不能与原生 s 共用结束事件。"""
    for token in state.tokens:
        if not token.nesting or "delimiter" not in token.meta:
            continue
        if token.tag == "s":
            token.tag = "del"
        # strong 的起止令牌均由靠近文字的一颗星或下划线生成。
        pos = token.meta.pop("delimiter")
        if token.nesting == 1:
            token.meta["edge"] = pos - int(token.tag == "strong")
        else:
            token.meta["edge"] = pos + len(token.markup) - 1


def _web_link(state: StateInline, silent: bool) -> bool:
    # 链接标签在同一 StateInline 的临时上界内解析，图片说明另有独立输入。
    if silent or state.posMax < len(state.src) or state.env.get(_LABEL):
        return False
    return not _order(state).open_labels and web_link(state)


def _bracket(state: StateInline, silent: bool) -> bool:
    """原分词器未能配成链接的方括号。闭合前的文字仍在候选标签内。"""
    if silent or state.posMax < len(state.src) or state.env.get(_LABEL):
        return False
    char = state.src[state.pos]
    if char not in "[]":
        return False
    order = _order(state)
    order.open_labels = max(0, order.open_labels + (1 if char == "[" else -1))
    state.pending += char
    state.pos += 1
    return True


def _link_text(state: StateInline) -> None:
    if state.env.get(_LABEL):
        return
    if any(mark in state.src for mark in (":", "@", ".", "&")):
        literal_links(state)


def configure_marks(parser: MarkdownIt) -> None:
    """沿用依赖的分词与令牌生成，只替换决定可见文字的边界和配对规则。"""
    parser.options["strikethrough_single_tilde"] = True
    parser.enable("strikethrough")
    parser.inline.ruler.at("strikethrough", _flanking(strikethrough.tokenize))
    parser.inline.ruler.at("emphasis", _flanking(emphasis.tokenize))
    parser.inline.ruler.before("text", "web_link", _web_link)
    # 转义、代码、属性、成功配对的链接和图片先由原规则消费。
    parser.inline.ruler.push("bracket", _bracket)
    parser.inline.ruler2.at("balance_pairs", _balance_pairs)
    parser.inline.ruler2.after("emphasis", "mark_boundaries", _mark_boundaries)
    parser.inline.ruler2.after("fragments_join", "literal_links", _link_text)
