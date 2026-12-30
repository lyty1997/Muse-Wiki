# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""逐项保留历次失配及正向对照，独立于 Hypothesis 的随机选择。"""

from __future__ import annotations

from html import unescape

from docrestore.output.markdown_refs import ReadingDocument
from docrestore.processing.table_dedup import table_signature_counts

from .checks import Checks, chunks
from .oracle import Oracle

# 原始网址、二次转换以及未闭合标签对照合并后 96 种写法。所有地址仅作文字分词。
_LINKS = (
    "https://example.org", "www.example.org", "a@example.org",
    "<https://example.org>", "hello.example.org", "ftp://example.org", "www.",
    "www.x", "www.a_b.org", "www.example", "https://a_b.org", "http://a",
    "https://测试.例/路径", "A+1@x.org", "阿a@example.org", "xhttps://example.org",
    "/a@example.org", "a@a", "a@example.org_", "a@1.2", "a@x.-",
    "[www.example.org](/u)", "`https://example.org`", "\\<https://example.org>",
    "https\\://example.org", "https&#58;//example.org", "a\\@example.org",
    "a&#64;example.org", "😀www.example.org", "a@x.org!", "a@x.org。",
    "https://example.org![内](images/a.png)", "https://example.org</a>尾",
    "<kbd title=\"www.example.org\">子</kbd>", "www._x", "a@x.org.", "-a@x.net",
    "https://x.com/path_abc", "**www.a.com**", "(www.example.org)",
    "www.example.org:88", "a@x.org", "https&#58;//localhost", "https://localhost",
    "文https&#58;//example.org", "文a&#64;example.org", "文a\\@example.org",
    "文a@example.org", "文https://example.org", "https&#58;//例.子", "https://例.子",
    "https&#58;//aa_bb.cc", "www&#46;local", "<span>乙</span>www.example.org",
    "<a href=\"www.example.org\">链接</a>", "&#x61;@example.org",
    "user&#43;one@example.org", "文www.example.org", "https&#58;//127.0.0.1",
    "(www&#46;example.org)", "[https://localhost]", "[https://localhost",
    "[x] https://localhost", "[x https://localhost]", "[x]y https://localhost",
    "\\[ https://localhost", "`[` https://localhost",
    "x [foo](y) https://localhost", "x [foo [https://localhost] bar]",
    "[x](t) [https://localhost]", "[x] **https://localhost**",
    "![https://localhost]", "[x][y] https://localhost",
    "[x] [y] https://localhost", "[x](https://localhost)",
    "[a] [https://example.org]", "[x] a@example.org", "甲 [a@example.org]",
    "甲 [文a@example.org]", "[x] 与[a](#) https://localhost", "x[题] text www.test",
    "[x] <span>文</span> https://localhost", "[https://例.测试]", "![https://例.测试]",
    "[www.example.org]", "[[https://localhost]]", "[[t] https://localhost]",
    "甲www.example.org https://localhost", "甲www.example.org https://例.测试",
    "甲www.example.org www.test", "[文a@example.org]", "[a@example.org]",
    "[[a](/) https://localhost]", "[a\\] https://localhost]",
    "</span>[x] https://localhost", "<span data-x=\"[\"> https://localhost",
)


_PREFIXES = (
    "前<a hidden>甲 ", "前<a hidden>甲\r\n\r\n",
    "\ufeff> 前<a hidden>甲 \\* &amp; 乙 ",
)


def _links(checks: Checks) -> None:
    assert len(set(_LINKS)) == 96
    image = "![尾](images/a.png)"
    for link in _LINKS:
        for prefix in _PREFIXES:
            text = f"{prefix}{link} 丙{image}</a>丁"
            checks.compare(text, [image], ("前", "丙", "丁"))
    checks.changes["链接与标签的三种上下文"] += 3 * len(_LINKS)

    for url, visible in (
        ("https://lab.org_&", False), ("https://lab.org_&amp;", True),
        ("https://lab.org_&#38;", False), ("https://lab.org_&a;&b;!", True),
        ("https://🧪.example.org", True), ("https://lab🧪_b.org", False),
        ("https://🧪", True), ("https&#58;//.", False),
        ("www.lab.org_&&amp;", False), ("www.lab.org_][tag]", True),
    ):
        for prefix in _PREFIXES:
            text = f"{prefix}{url} 丙{image}</a>丁"
            tree = checks.compare(text, [image], ("前", "甲", "丙", "丁"))
            assert tree.images[0].visible == visible
            raw = text.encode()
            end = len(prefix.encode()) if visible else raw.index(b"</a>") + 4
            assert ReadingDocument(text).markup()[1] == [(raw.index(b"<a"), end)]
            indexed = chunks(text)
            assert "甲" not in indexed
            assert ("丙" in indexed) == visible
            checks.changes["原文网址与尾串"] += 1

    # 标注隐藏部分和允许重新起始的后缀。原文和解码后文字长度可能不同。
    suffix = "b@example.org"
    retries = [
        *(("/a" + sep, suffix) for sep in "+.-_"),
        ("/a+", suffix.replace("@", "&#64;")),
        ("/ab@example.org", ""), ("", "a+" + suffix),
        ("/1+", "1@example.org"), ("文", "a@a.b"), ("文", "a@a.b.-"),
        ("文a@a.-b", ""), ("文a@a._b", ""), ("", "a@.a"), ("文", "www.a@z.com"),
        ("文xx+", "www.foo&commat;example.org"),
    ]
    for before, after in retries:
        for prefix in _PREFIXES:
            left = prefix + before
            text = f"{left}{after} 丙{image}</a>丁"
            tree = checks.compare(text, [image], ("前", "甲", "丙", "丁"))
            shown = unescape(after) + " 丙" if after else ""
            assert tree.text.replace("\n", "") == "前" + shown + "丁"
            raw = text.encode()
            end = len(left.encode()) if after else raw.index(b"</a>") + 4
            assert ReadingDocument(text).markup()[1] == [(raw.index(b"<a"), end)]
            indexed = chunks(text)
            assert "甲" not in indexed
            assert ("丙" in indexed) == bool(after)
            if after:
                assert after + " 丙" in indexed
            checks.changes["邮箱起点与可见后缀"] += 1

    for start, stop, visible in (
        ("<a><span hidden>", "</span></a>", True),
        ("<a><del hidden>", "</del></a>", True),
        ("<a><strong hidden>", "</strong></a>", False),
        ("<span hidden><a>", "</a></span>", False),
        ("<a><button hidden>", "</button></a>", False),
    ):
        for address in ("/a+b@example.org", "a+b@example.org", "/ab@example.org"):
            text = f"前{start}{address} 丙{image}{stop}丁"
            tree = checks.compare(text, [image], ("前", "丙", "丁"))
            assert tree.images[0].visible == (visible and address != "/ab@example.org")
            assert ("丙" in chunks(text)) == tree.images[0].visible
            checks.changes["活动格式与普通子节点"] += 1


def _link_records(checks: Checks) -> None:
    """原图路径和位置次序都相同，只有链接导致正文和该图位的可见性改变。"""
    image = "![尾](images/a.png)"
    for wrapper in (
        "{}", "<table><tr><td>x\n\n{}\n\n<td>值</table>",
        "| 题 | 说明 |\n|---|---|\n| {} | 值 |",
        "<table><caption>\n\n{}\n\n</caption><tr><td>值</table>",
    ):
        for tag, end, visible, hidden in (
            ("<a hidden>", "</a>", "/a+b@example.org", "/ab@example.org"),
            ("<a hidden>", "</a>", "文a@a.b", "文a@a.-b"),
            ("<a hidden>", "</a>", "https://lab.org_&amp;", "https://lab.org_&"),
            ("<a hidden>", "</a>", "https://🧪.example.org", "https://lab🧪_b.org"),
            ("<a><span hidden>", "</span></a>", "/a+b@example.org", "/ab@example.org"),
        ):
            template = wrapper.format(f"前{tag}甲 {{}} 丙{image}{end}丁")
            source, altered = template.format(visible), template.format(hidden)
            markers = ("前", "丙", "丁")
            before = checks.compare(source, [image], markers)
            after = checks.compare(altered, [image], markers)
            assert "丙" in before.text
            assert before.images[0].visible
            assert "丙" not in after.text
            assert not after.images[0].visible
            checks.refinement("链接遮掉图文", source, altered, accept=False)
            checks.refinement("链接显露图文", altered, source, accept=False)
            if visible.startswith("/"):
                same = source.replace("@", "&#64;")
                tree = checks.compare(same, [image], markers)
                assert (before.text, before.images) == (tree.text, tree.images)
                checks.refinement("链接等价实体", source, same, accept=True)


def _records(checks: Checks) -> None:
    image = "![图](images/a.png)"
    for pattern in ("`{}`", "<code>{}</code>", "<span hidden>{}</span>"):
        first, second = pattern.format(1), pattern.format(11)
        text = f"读数 {first}{image}{second}"
        checks.refinement("同名事件换位", text, f"读数 {second}{image}{first}",
                          accept=False)
        checks.refinement("等价格式", text, text.replace("读数", "**读数**"),
                          accept=True)
    a = "第一站<span hidden>X</span>"
    b = "第二站<span hidden>Y</span>"
    checks.refinement("备注留在原段", a + "\n\n" + b,
                      b.replace("Y", "X") + "\n\n" + a.replace("X", "Y"), accept=False)
    for alt in (r"1\~2 mg、3\~4 mg", r"1\*2、3\*4"):
        for target in ("(images/a.png)", "[图　例]"):
            image = f"![{alt}]{target}"
            doc = f"|甲|乙|\n|---|---|\n|值|{image}|\n\n[图　例]: images/a.png"
            wrong = doc.replace("\\", "")
            before = checks.compare(doc, [image], ("值",))
            after = checks.compare(wrong, [image.replace("\\", "")], ("值",))
            assert before.images != after.images
            assert table_signature_counts(doc) != table_signature_counts(wrong)
            checks.refinement("移除图注转义", doc, wrong, accept=False)


def history(oracle: Oracle) -> None:
    checks = Checks(oracle)
    _records(checks)
    _links(checks)
    _link_records(checks)
    img = '<img hidden src="images/a.png">'
    for wrapped in (f"**{img}**", f"~~{img}~~", f"[{img}](/u)", f"> - {img}"):
        checks.compare(wrapped, [img], ())
        assert not chunks(wrapped)
    assert img in chunks(f"`{img}`")
    checks.report("历史回放")
