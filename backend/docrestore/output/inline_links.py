# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""在已确定的行内普通文字中识别 GFM 自动链接，保留原始边界。"""

from __future__ import annotations

import re
from collections.abc import Iterator
from unicodedata import category

from markdown_it.rules_inline import StateInline
from markdown_it.token import Token

# 原文按 micromark 的次序先尝试邮箱。点号只有后接字母或数字才属于域名，
# 不能在最后一段不合格时回溯成更短的邮箱。这里匹配语法，不校验地址是否可投递。
_WEB = re.compile(r"(?<![a-z])https?://|www\.", re.I | re.ASCII)
_RAW_START = re.compile(
    r"(?<![\w+./-])(?P<mail>[\w+.-]++@[\w-]*+(?:\.[a-z0-9][\w-]*+)++(?<=[a-z]))"
    rf"|(?P<web>{_WEB.pattern})",
    re.I | re.ASCII,
)
# 解码后的普通文字按 mdast 先分网址，再在各个剩余文本节点中分邮箱。
_LOCAL = re.compile(r"[\w+.-]++", re.ASCII)
_LOCAL_BREAK = re.compile(r"[_.+-]")
_DOMAIN = re.compile(r"@[\w-]++(?:\.[\w-]++)++(?<=[a-zA-Z])", re.ASCII)
_TEXT = {"text", "text_special"}
_BREAK = re.compile(r"[ \t\\]*(?:\r\n?|\n)[ \t]*")
# JS 空白相对 Python 排除四个分隔控制符和 NEL，包含 BOM。
_STOP = re.compile(r"[^\S\x1c-\x1f\x85]|[<\ufeff]|\](?=[(\[])")
_TRAIL = "!\"'),.*:;?]_~"
_HOST = re.compile(r"[A-Za-z0-9_.-]+")


def _raw_end(text: str, start: int) -> int:
    """从终点回扫一次完整尾串，避免每个标点向前试读整个剩余路径。"""
    stop = _STOP.search(text, start)
    limit = end = stop.start() if stop else len(text)
    while end > start and text[end - 1] in _TRAIL:
        end -= 1
        if text[end] == ";":
            # 只要求 &、至少一个 ASCII 字母和分号。裸 & 和数字实体仍在路径内。
            i = end
            while i > start and text[i - 1].isascii() and text[i - 1].isalpha():
                i -= 1
            if start < i < end and text[i - 1] == "&":
                end = i - 1
    # 原文路径从左到右接受配对的右括号，遇到首个普通尾标即停止。
    pairs = text.count("(", start, end) - text.count(")", start, end)
    while pairs > 0 and end < limit and text[end] == ")":
        end += 1
        pairs -= 1
    return end


def _web_end(text: str, match: re.Match[str]) -> int | None:
    """字符分类与 GFM 的 www 和协议前缀分开判断。"""
    pos = match.end()
    if pos == len(text):
        return None
    www = match[0][0] in "wW"
    if www and match.start():
        prev = text[match.start() - 1]
        if prev not in " \t\r\n(*_[]~":
            return None
    if not www and (ord(text[pos]) < 32 or text[pos] == "\x7f" or gfm_edge(text[pos])):
        return None
    start = match.start() if www else pos
    end = _raw_end(text, start)
    domain = text[start:end]
    for i, char in enumerate(domain):
        if char not in "-._" and gfm_edge(char):
            domain = domain[:i]
            break
    if not domain or any("_" in label for label in domain.rsplit(".", 2)[-2:]):
        return None
    return end


def web_link(state: StateInline) -> bool:
    """首次分词只识别原始的地址。路径中的标记不再生成图片或强调。"""
    start = state.pos
    # 一次找最近的 URL 或原分词边界。逐个 www 链接重扫整行会导致平方耗时。
    first = re.compile(_RAW_START.pattern + "|" + state.md.inline.terminator_re.pattern,
                       re.I | re.ASCII)
    end: int | None
    # 前界不成立的 www 仍属普通文字，不应让 text 一次吞掉后续的有效网址。
    for match in first.finditer(state.src, start):
        if not match["web"]:
            if not match["mail"]:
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


def gfm_edge(char: str) -> int:
    """与 micromark 一样检查相邻 UTF-16 单元。代理项本身不是标点或符号。"""
    if not char or char in "\t\n\v\f\r\ufeff" or category(char).startswith("Z"):
        return 1
    return 2 if ord(char) <= 0xFFFF and category(char)[0] in "PS" else 0


def _decoded_end(text: str, match: re.Match[str]) -> int | None:
    """与 mdast 的二次转换一致。已解码文字须有词界，域名至少分为两段。"""
    if match.start() and not gfm_edge(text[match.start() - 1]):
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
    value = text[start:end].rstrip("!\"&'),.:;<>?]}")
    if not value:
        return None
    # 二次转换会连同右括号之前的尾标一起收回，与原文分词的判定不同。
    last = start + len(value)
    pairs = value.count("(") - value.count(")")
    while pairs > 0 and (close := text.find(")", last, end)) >= 0:
        last = close + 1
        pairs -= 1
    return last


def _emails(text: str, start: int, stop: int) -> Iterator[tuple[int, int, str]]:
    """起点被拒绝时继续试同一局部名内的词界。所有后缀共用一次域名判定。"""
    if text.find("@", start, stop) < 0:
        return
    cursor = start
    for local in _LOCAL.finditer(text, start, stop):
        domain = _DOMAIN.match(text, local.end(), stop)
        first = max(local.start(), cursor)
        if domain is None or first >= local.end():
            continue
        # 斜杠是标点，但不能作为邮箱的直接前界。接受后不能重用已占用的域名。
        if first > start and (text[first - 1] == "/" or not gfm_edge(text[first - 1])):
            # 局部名只含 ASCII 字母、数字和四种标点。跳过不可能成为词界的整段。
            boundary = _LOCAL_BREAK.search(text, first, local.end() - 1)
            if not boundary:
                continue
            first = boundary.end()
        cursor = domain.end()
        yield first, cursor, "mailto:" + text[first:cursor]


def _addresses(text: str) -> Iterator[tuple[int, int, str]]:
    cursor = 0
    for match in _WEB.finditer(text):
        if match.start() < cursor:
            continue
        end = _decoded_end(text, match)
        if end is None:
            continue
        yield from _emails(text, cursor, match.start())
        prefix = "http://" if match[0][0] in "wW" else ""
        yield match.start(), end, prefix + text[match.start():end]
        cursor = end
    yield from _emails(text, cursor, len(text))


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
