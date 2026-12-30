# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""固定种子的语义生成。输入维度受设计约束，失败时由 Hypothesis 缩减。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from html import unescape
from typing import TypeVar

from hypothesis import Phase, given, seed, settings, strategies as st

from docrestore.output.exporters.html_table import parse_tables
from docrestore.output.markdown_refs import _PARSER, ReadingDocument
from docrestore.processing.table_dedup import table_signature_counts
from tests.library.test_reading import parse

from .checks import Checks, chunks
from .oracle import Oracle


@dataclass(frozen=True)
class Format:
    bom: bool
    crlf: bool
    value: int

    def wrap(self, text: str) -> str:
        return ("\ufeff" if self.bom else "") + self.lines(text)

    def lines(self, text: str) -> str:
        return text.replace("\n", "\r\n") if self.crlf else text


_FORMAT = st.builds(Format, st.booleans(), st.booleans(), st.integers(1, 999))
# 开始、前后同级、结束。由独立 HTML 树判定省略和补全是否等价。
_CONTAINERS = (
    ("<ul>", "li", "li", "</ul>"),
    ("<ol><li><ul>", "li", "li", "</ul></li></ol>"),
    ("<dl>", "dt", "dd", "</dl>"),
    ("<div>", "p", "p", "</div>"),
    ("<table><tr>", "td", "td", "</tr></table>"),
    ("<table><tr>", "th", "td", "</tr></table>"),
    ("<table><tr><td><ol>", "li", "li", "</ol></td></tr></table>"),
)
_CONTAINER = st.tuples(
    _FORMAT, st.sampled_from(_CONTAINERS), st.booleans(), st.booleans(),
)


def container(
    checks: Checks, item: tuple[Format, tuple[str, str, str, str], bool, bool],
) -> None:
    fmt, (left, first, second, right), reverse, nested = item
    image = '<img src="images/a.png" alt="图">'
    secret, body, title = f"隐{fmt.value}😀", "正文甲", "后章"
    lead, follow = (body, secret) if reverse else (secret, body)
    prefix = "<b>" if nested else ""
    suffix = "</b>" if nested else ""
    variants = []
    for explicit in (False, True):
        one = f"<{first}{'' if reverse else ' hidden'}>{prefix}{lead}{image}{suffix}"
        two = f"<{second}{' hidden' if reverse else ''}>{follow}{image}"
        if explicit:
            one += f"</{first}>"
            two += f"</{second}>"
        fragment = fmt.wrap(left + one + two + right)
        source = fragment + fmt.lines(f"\n\n# {title}\n\n尾")
        expected = checks.compare(
            source, [image, image], (secret, body, title), fragment=fragment,
        )
        assert [v.visible for v in expected.images] == [reverse, not reverse]
        result = chunks(source)
        assert secret not in result
        assert body in result
        assert title in result
        variants.append(expected.html)
    assert variants[0] == variants[1]
    checks.changes["省略同级与父级前的结束标签"] += 1


# 预期由 GFM 和 HTML 树给出，涵盖分词时判定和解码后的二次转换。
_LINKS = (
    "https://localhost", "https&#58;//localhost", "https&#58;//example.org",
    "文https&#58;//example.org", "[https://localhost]", "www.example.org",
    "www. https://localhost", "a@example.org", "a&#64;example.org", r"a\@example.org",
    "`https://localhost`", "[指向](/u)", "<https://localhost>", "文a@example.org",
    "&#x61;@example.org", "www&#46;local", "字 &amp; &#x4E2D; " + r"\*",
)


@dataclass(frozen=True)
class Address:
    """生成时记录每个显示字符的原始写法，不使用生产分词器反推位置。"""

    units: tuple[str, ...]

    @property
    def raw(self) -> str:
        return "".join(self.units)

    def check(self, source: str, visible: str, indexed: str) -> None:
        data = source.encode()
        start = data.index(b"<a hidden>")
        if visible:
            right = self.units[-len(visible):]
            assert visible == "".join(unescape(s.removeprefix("\\")) for s in right)
            suffix = "".join(right)
            prefix = self.raw.removesuffix(suffix)
            end = data.index(self.raw.encode()) + len(prefix.encode())
            assert suffix in indexed
        else:
            end = data.index(b"</a>") + len(b"</a>")
        assert ReadingDocument(source).markup()[1] == [(start, end)], (source, visible)


@st.composite
def _address(draw: st.DrawFn) -> Address:
    # 先生成局部名的词段和分界，允许多个重试位置。每个单位恰好解码为一个字符。
    lead = draw(st.sampled_from(("/", "", "文", "😀", "(", "&#47;", r"\/", "／")))
    word = st.text(alphabet="abZ19", min_size=1, max_size=4)
    parts = list(draw(word))
    for _ in range(draw(st.integers(0, 2))):
        sign = draw(st.sampled_from(("+", ".", "-", "_")))
        parts.append(draw(st.sampled_from((sign, "\\" + sign, f"&#{ord(sign)};"))))
        parts.extend(draw(word))
    at = draw(st.sampled_from(("@", "&#64;", r"\@", "&commat;")))
    domain = draw(st.sampled_from(("example", "a-b", "x_1", "x.y", "1", "")))
    dot = draw(st.sampled_from((".", "&#46;", r"\.")))
    tail = draw(st.sampled_from((
        "org", "a", "x2", "y_", "a-", "org.", "x.a", "-a", "_b", "c.-",
    )))
    if lead:
        parts.insert(0, lead)
    return Address((*parts, at, *domain, dot, *tail))


@st.composite
def _web_address(draw: st.DrawFn) -> str:
    """分别生成协议、标签及尾串。以锁定的独立树决定原文或解码阶段是否接受。"""
    prefix = draw(st.sampled_from((
        "https://", "http://", "www.", "https&#58;//", r"https\://", "www&#46;",
    )))
    segment = st.sampled_from((
        "lab", "org", "a_b", "🧪", "lab🧪_b", "例", "a-", "a÷_b", "x_", "",
    ))
    host = ".".join(draw(st.lists(segment, min_size=1, max_size=3)))
    path = draw(st.sampled_from(("", "_", "._", "/(x", "/?x=1", "/((a.)")))
    parts = st.sampled_from((
        "&", "&amp;", "&#38;", "&abc;", "&a1;", "_", "!", ".", ")", "][tag]", "](u)",
        "\u3000余", "\ufeff余", "?", "~",
    ))
    return prefix + host + path + "".join(draw(st.lists(parts, max_size=3)))


_LinkCase = tuple[Format, str | Address, str, bool, bool, bool, str]


def _links(value: st.SearchStrategy[str | Address]) -> st.SearchStrategy[_LinkCase]:
    return st.tuples(
        _FORMAT, value, st.sampled_from(("", "> ", "- ", "## ")),
        st.booleans(), st.booleans(), st.booleans(),
        st.sampled_from(("span", "del", "strong", "button")),
    )


_LINK = _links(st.one_of(_address(), st.sampled_from(_LINKS)))
_WEB = _links(_web_address())


def web(checks: Checks, item: _LinkCase) -> None:
    link(checks, item, check_web=True)


def link(checks: Checks, item: _LinkCase, *, check_web: bool = False) -> None:
    fmt, value, prefix, split, same, html, scope = item
    token = value.raw if isinstance(value, Address) else value
    path = "images/a.png" if same else "images/b.png"
    left = f'<img src="{path}" alt="内">' if html else f"![内]({path})"
    right = "![外](images/a.png)"
    one, two, three = f"初{fmt.value}😀", "转折", "终点"
    gap = "\n\n" + prefix if split else " "
    source = fmt.wrap(
        f"{prefix}前<a hidden>{one}{gap}{token} {two}{left}</a>{three}{right}",
    )
    expected = checks.compare(source, [left, right], (one, two, three))
    assert one not in expected.text
    assert three in expected.text
    assert expected.images[-1].visible
    text = chunks(source)
    assert one not in text
    assert (two in text) == (two in expected.text), (source, expected, text)
    assert three in text
    if check_web:
        # 只比较图位会漏掉错误截断的链接。样本中的链接只有一段网址文字。
        actual = [
            children[i + 1].content
            for block in _PARSER.parse(source)
            if (children := block.children)
            for i, t in enumerate(children) if t.type == "link_open"
        ]
        assert actual == expected.links, (source, actual, expected.links)
        checks.changes["网址成立" if actual else "网址未成立"] += 1
    if isinstance(value, Address):
        middle = expected.text.replace("\n", "").split("前", 1)[1].removesuffix(three)
        value.check(source, middle.removesuffix(" " + two), text)
        checks.changes["结构化邮箱可见" if middle else "结构化邮箱隐藏"] += 1
    checks.changes["段间链接" if split else "段内链接"] += 1

    # 同样的候选放入旧链接的不同子节点。新链接可能结束父级，子节点未必一起结束。
    nested = fmt.wrap(
        f"{prefix}前<a hidden>{one}{gap}<{scope} hidden>藏 {token} {two}{left}"
        f"</{scope}>回</a>{three}{right}",
    )
    marks = (one, "藏", two, "回", three)
    tree = checks.compare(nested, [left, right], marks)
    indexed = chunks(nested)
    for mark in marks:
        assert (mark in tree.text) == (mark in indexed), (nested, tree, indexed)
    checks.changes[f"链接内嵌 {scope}"] += 1


_CAPTIONS = (
    r"1\~2 mg、3\~4 mg", "1~2~~3~4", "1~2*3~4*5", "1*2~3*4~5",
    "1~~2~~3", "1&amp;2", "1&#126;2", "1`~字~`2", "**3** ~4~",
    r"1\*2 mg、3\*4 mg", "`</td>`", "&lt;/td&gt;", "1~2~3",
)
_CAPTION = st.tuples(
    _FORMAT, st.sampled_from(_CAPTIONS), st.booleans(), st.booleans(), st.booleans(),
)


def entities(value: str) -> str:
    return "".join(f"&#{ord(c)};" for c in value)


def caption(checks: Checks, item: tuple[Format, str, bool, bool, bool]) -> None:
    fmt, marked, reference, early, html = item
    target = "[图　例]" if reference else "(images/a.png)"
    definition = "[图　例]: images/a.png\n\n" if reference else ""
    value = f"图{fmt.value}😀{marked}"

    def row(alt: str) -> tuple[str, str]:
        image = f"![{alt}]{target}"
        if html:
            table = f"<table><caption>\n\n{image}\n\n</caption><tr><td>值</table>"
        else:
            table = f"|题|图例|\n|---|---|\n|值|{image}|"
        doc = definition + table if early else table + "\n\n" + definition
        return fmt.wrap(doc), image

    source, literal = row(value)
    original = checks.compare(source, [literal], ("值",))
    visible = original.images[0].alt
    equal, literal = row(entities(visible))
    other, other_literal = row(entities(visible + "0"))
    assert checks.compare(equal, [literal], ("值",)).images == original.images
    assert checks.compare(other, [other_literal], ("值",)).images != original.images
    counts = table_signature_counts(source)
    assert counts
    assert counts == table_signature_counts(equal)
    assert counts != table_signature_counts(other)
    checks.refinement("图注等价实体", source, equal, accept=True)
    checks.refinement("图注读数改变", source, other, accept=False)


_TABLE = st.tuples(_FORMAT, st.booleans(), st.booleans(), st.booleans(), st.booleans())


def table(checks: Checks, item: tuple[Format, bool, bool, bool, bool]) -> None:
    fmt, captioned, reverse, explicit, literal = item
    path = "images/a.png"
    image = f'<img alt="图" src="{path}">'
    empty = '<img alt="图" src="">'
    hidden = "隐格"
    value = f"值{fmt.value}😀"
    raw = f"\n\n`</td>` {value}\n\n" if literal else value
    title = "表题"
    images = [image, empty] if captioned else [empty, image]

    def build(close: bool, *, swap: bool = False, move: bool = False) -> str:
        end = "</td>" if close else ""
        first, last = reversed(images) if move else images
        heading = f"<caption>{title}{first}" if captioned else ""
        if captioned and close:
            heading += "</caption>"
        cells = [f"<td hidden>{hidden}{end}", f"<td>{raw}{end}"]
        if reverse != swap:
            cells.reverse()
        tail = last if captioned else first + last
        return fmt.wrap(f"<table>{heading}<tr>{''.join(cells)}<td>{tail}{end}</table>")

    source = build(explicit)
    equal = build(not explicit)
    expected = checks.compare(source, images, (hidden, value))
    assert checks.compare(equal, images, (hidden, value)).cells == expected.cells
    fields = [hidden, fmt.lines(raw)]
    if reverse:
        fields.reverse()
    for doc in (source, equal):
        grid, = [b.table for b in parse(doc).blocks if b.table]
        actual = [(c.row, c.column, doc.encode()[c.value.start:c.value.end].decode())
                  for c in grid.cells]
        tail = empty if captioned else empty + image
        assert actual == [(1, 1, fields[0]), (1, 2, fields[1]), (1, 3, tail)]
        raw_cells = [cell[0] for cell in parse_tables(doc)[0][0]]
        assert raw_cells == [*(v.strip() for v in fields), ""]
        indexed = chunks(doc)
        assert indexed.count(value) == 1
        assert hidden not in indexed
        assert (title in indexed) == captioned
    assert len(expected.cells) == 3
    assert value in expected.cells[0 if reverse else 1]
    assert hidden not in expected.text
    assert table_signature_counts(source) == table_signature_counts(equal)
    checks.refinement("表格等价闭合", source, equal, accept=True)
    checks.refinement("显隐格换位", source, build(explicit, swap=True), accept=False)
    moved = build(explicit, move=True)
    checks.refinement("可用与空图换位", source, moved, accept=False)
    rival = source.replace(value, "另值")
    stolen = rival + fmt.lines("\n\n") + source.lstrip("\ufeff").replace(image, empty)
    checks.refinement("跨表借图", source, stolen, accept=False)


_T = TypeVar("_T")


def _run(
    oracle: Oracle, budget: int, number: int, strategy: st.SearchStrategy[_T],
    check: Callable[[Checks, _T], None],
) -> None:
    checks = Checks(oracle)

    @seed(number)
    @settings(
        database=None, deadline=None, max_examples=budget, report_multiple_bugs=False,
        phases=(Phase.generate, Phase.shrink),
    )
    @given(strategy)
    def replay(item: _T) -> None:
        checks.generated += 1
        check(checks, item)

    print("开始", check.__name__, number, budget, flush=True)
    replay()
    assert checks.generated == budget
    checks.report(check.__name__, number)


def properties(oracle: Oracle, budget: int) -> None:
    _run(oracle, budget, 269_101, _CONTAINER, container)
    _run(oracle, budget, 269_102, _LINK, link)
    _run(oracle, budget, 269_103, _CAPTION, caption)
    _run(oracle, budget, 269_104, _TABLE, table)
    _run(oracle, budget, 269_106, _WEB, web)
