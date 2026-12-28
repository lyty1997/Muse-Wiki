# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: Apache-2.0

"""在已确定的行内普通文字中识别 GFM 自动链接，保留原始边界。"""

from __future__ import annotations

import re
from collections.abc import Iterator
from unicodedata import category

from markdown_it.rules_inline import StateInline
from markdown_it.token import Token

# 只识别 GFM 的三类前缀，不做通用域名猜测。邮箱须有点，最后一段以字母结束。
_WEB = re.compile(r"(?<![a-z])https?://|www\.", re.I | re.ASCII)
_START = re.compile(
    rf"(?P<web>{_WEB.pattern})"
    r"|(?<![a-z0-9_+./-])[a-z0-9_+.-]++@(?P<host>[a-z0-9_-]++(?:\.[a-z0-9_-]++)+)",
    re.I | re.ASCII,
)
_TEXT = {"text", "text_special"}
_BREAK = re.compile(r"[ \t\\]*(?:\r\n?|\n)[ \t]*")
_TRAIL = "!\"&'),.*:;<?]_~"
_STOP = re.compile(r"[\s<]|\]\(")
_HOST = re.compile(r"[A-Za-z0-9_.-]+")


def _web_end(text: str, match: re.Match[str]) -> int | None:
    """字符分类与 GFM 的 www 和协议前缀分开判断。"""
    pos = match.end()
    www = match[0][0] in "wW"
    if www and match.start():
        prev = text[match.start() - 1]
        if prev not in " \t\r\n(*_[]~":
            return None
    if not www and (pos == len(text) or text[pos].isspace()
                    or category(text[pos])[0] in "CPS"):
        return None
    stop = _STOP.search(text, pos)
    end = stop.start() if stop else len(text)
    value = text[match.start():end].rstrip(_TRAIL)
    # 路径中已经配对的右括号属于地址。
    paired = min(value.count("(") - value.count(")"), end - match.start() - len(value))
    while paired > 0 and text[match.start() + len(value)] == ")":
        value += ")"
        paired -= 1
    start = 0 if www else len(match[0])
    domain = value[start:]
    for i, char in enumerate(domain):
        if char not in "-._" and category(char)[0] in "PS":
            domain = domain[:i]
            break
    if not domain or any("_" in label for label in domain.split(".")[-2:]):
        return None
    return match.start() + len(value)


def web_link(state: StateInline) -> bool:
    """首次分词只识别原始的地址。路径中的标记不再生成图片或强调。"""
    start = state.pos
    # 一次找最近的 URL 或原分词边界。逐个 www 链接重扫整行会导致平方耗时。
    first = re.compile(_START.pattern + "|" + state.md.inline.terminator_re.pattern,
                       re.I | re.ASCII)
    end: int | None
    # 前界不成立的 www 仍属普通文字，不应让 text 一次吞掉后续的有效网址。
    for match in first.finditer(state.src, start):
        if not match["web"]:
            if not match["host"] or not match[0][-1].isalpha():
                return False
            end, prefix = match.end(), "mailto:"
            break
        end = _web_end(state.src, match)
        if end is not None:
            prefix = "http://" if match[0][0] in "wW" else ""
            break
        if match[0][0] in "hH":
            # 未成立的协议内含原分词器的冒号边界。
            return False
    else:
        return False
    state.pending += state.src[start:match.start()]
    value = state.src[match.start():end]
    opening = state.push("link_open", "a", 1)
    opening.meta["edge"] = match.start()
    opening.attrs = {"href": prefix + value}
    state.push("text", "", 0).content = value
    state.push("link_close", "a", -1).meta["edge"] = end - 1
    state.pos = end
    return True


def _word_boundary(text: str, first: int) -> bool:
    if not first:
        return True
    prev = text[first - 1]
    return prev.isspace() or (ord(prev) <= 0xFFFF and category(prev)[0] in "PS")


def _decoded_end(text: str, match: re.Match[str]) -> int | None:
    """与 mdast 的二次转换一致。已解码文字须有词界，域名至少分为两段。"""
    if not _word_boundary(text, match.start()):
        return None
    www = match[0][0] in "wW"
    start = match.start() if www else match.end()
    host = _HOST.match(text, start)
    if not host:
        return None
    parts = host[0].split(".")
    if len(parts) < 2 or any(
        p and ("_" in p or not any(c.isalnum() for c in p)) for p in parts[-2:]
    ):
        return None
    end = host.end()
    while end < len(text) and text[end] not in " \t\r\n":
        end += 1
    return match.start() + len(text[match.start():end].rstrip("!\"&'),.:;<>?]}"))


def _addresses(text: str) -> Iterator[tuple[int, int, str]]:
    cursor = 0
    for match in _START.finditer(text):
        if match.start() < cursor:
            continue
        if match["web"]:
            end = _decoded_end(text, match)
            if end is None:
                continue
            prefix = "http://" if match[0][0] in "wW" else ""
        else:
            if not match[0][-1].isalpha() or not _word_boundary(text, match.start()):
                continue
            end, prefix = match.end(), "mailto:"
        cursor = end
        yield match.start(), end, prefix + text[match.start():end]


def _positions(group: list[Token], start: int, edges: Iterator[int]) -> Iterator[int]:
    """只投影用到的边界。实体、转义按解析器给出的原文宽度推进。"""
    end = 0
    parts = iter(group)
    for edge in edges:
        while edge > end:
            token = next(parts)
            end += len(token.content)
            raw = token.markup if token.type == "text_special" else token.content
            start += len(raw)
        yield start - (end - edge)


def _links(group: list[Token], start: int) -> Iterator[Token]:
    text = "".join(t.content for t in group)
    matches = list(_addresses(text))
    if not matches:
        yield from group
        return
    edges = (edge for a, b, _ in matches for edge in (a, b))
    positions = _positions(group, start, edges)
    level = group[0].level
    cursor = 0
    for first, last, target in matches:
        left, right = next(positions), next(positions)
        if first > cursor:
            yield Token("text", "", 0, level=level, content=text[cursor:first])
        yield Token("link_open", "a", 1, level=level, attrs={"href": target},
                    meta={"edge": left})
        yield Token("text", "", 0, level=level + 1, content=text[first:last])
        yield Token("link_close", "a", -1, level=level,
                    meta={"edge": right - 1})
        cursor = last
    if cursor < len(text):
        yield Token("text", "", 0, level=level, content=text[cursor:])


def _after(token: Token, text: str, start: int) -> int:
    if token.type in {"softbreak", "hardbreak"}:
        line = _BREAK.match(text, start)
        return line.end() if line else start
    if "edge" in token.meta:
        width = len(token.markup) if token.nesting == 1 and token.tag != "a" else 1
        return int(token.meta["edge"]) + width
    return int(token.meta.get("source_end", start))


def literal_links(state: StateInline) -> None:
    """只展开普通文本，原生 a 由 HTML 作用域处理，Markdown 链接标签不再嵌套链接。"""
    tokens = state.tokens
    result: list[Token] = []
    i = start = 0
    linked = False
    while i < len(tokens):
        token = tokens[i]
        if token.type == "link_open" or token.type == "link_close":
            linked = token.nesting == 1
        if linked or token.type not in _TEXT:
            result.append(token)
            start = _after(token, state.src, start)
            i += 1
            continue
        j = i
        while j < len(tokens) and tokens[j].type in _TEXT:
            j += 1
        group = tokens[i:j]
        result.extend(_links(group, start))
        start += sum(len(t.markup if t.type == "text_special" else t.content)
                     for t in group)
        i = j
    tokens[:] = result
