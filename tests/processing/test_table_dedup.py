# Copyright 2026 @lyty1997
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# This file contains material from the public DocRestore baseline at
# 19ca6b1444758d076d5c3e66b78f68d0066a4694. Original portions remain under Apache-2.0.
# DocRestore Pro modified this file after 2026-07-03.

"""HTML 表格去重测试。"""

from __future__ import annotations

import pytest

from docrestore.output.markdown_refs import placed_images, reading_markup
from docrestore.processing.table_dedup import (
    _table_signature,
    dedup_html_tables,
    table_signature_counts,
)
from docrestore.pipeline.pipeline import (
    _preserves_document, _preserves_protected_records,
)


def _table(*rows: list[str]) -> str:
    """快捷构造 <table>。每行是 cell 列表。"""
    tr_blocks = []
    for cells in rows:
        td = "".join(f"<td>{c}</td>" for c in cells)
        tr_blocks.append(f"<tr>{td}</tr>")
    return f"<table border=1>{''.join(tr_blocks)}</table>"


def test_signatures_distinguish_real_tables_from_display_examples() -> None:
    first = _table(["甲", "乙"])
    second = "| 读数 | 单位 |\n| --- | --- |\n| 10 | mV |"
    expected = table_signature_counts(first) + table_signature_counts(second)
    assert table_signature_counts(f"{first}\n{second}") == expected
    assert not table_signature_counts(f"$$\n\n{second}\n\n$$")


@pytest.mark.parametrize("layout", [
    "|读数|标签|\n|---|---|\n|甲|{}|",
    "<table><tr><td>甲\n\n{}\n\n</td></tr></table>",
    "<table><caption>甲\n\n{}\n\n</caption><tr><td>乙</table>",
    "<table><tr><td>外<table><tr><td>内\n\n{}\n\n</table></table>",
])
@pytest.mark.parametrize("role", ["value", "direct", "reference"])
@pytest.mark.parametrize("width", [1, 2])
def test_record_uses_full_document_inline_grammar(
    layout: str, role: str, width: int,
) -> None:
    path, label = "images/0.png", "读　数"
    target = f"({path})" if role == "direct" else f"[{label}]"
    suffix = f"\n\n[{label}]: {path}" if role == "reference" else ""

    parts = ("1", "2 mg、3", "4 mg")

    def make(delimiter: str) -> str:
        value = (delimiter * width).join(parts)
        slot = value if role == "value" else f"![{value}]{target}"
        return (layout.format(slot) + suffix).replace("\n", "\r\n")

    literal, formatted, entity = make(r"\~"), make("~"), make("&#126;")
    for raw in (literal, formatted, entity):
        if role != "value":
            expected = ("~" * width if raw != formatted else "").join(parts)
            images, _ = reading_markup(raw)
            image, = [im for row in images.values() for im in row]
            use, = placed_images(raw, for_reading=True)
            assert image.display_alt == use[-1] == expected
            assert image.path == use[-2] == path
    original = table_signature_counts(literal)
    assert original
    assert original == table_signature_counts(entity)
    assert original != table_signature_counts(formatted)
    for protected in (False, True):
        for pages in (None, ["sample"]):
            assert _preserves_document(literal, entity, pages, protected=protected)
            for before, after in ((literal, formatted), (formatted, literal)):
                assert not _preserves_document(
                    before, after, pages, protected=protected,
                )


@pytest.mark.parametrize("syntax", [
    '<img src="images/a.png" alt="{}">',
    "\n\n![`{}`](images/a.png)\n\n",
    "\n\n![${}$](images/a.png)\n\n",
])
def test_literal_alt_is_not_reparsed_as_markdown(syntax: str) -> None:
    value = "1~2 mg、3~4 mg"
    raw = _table([syntax.format(value)])
    use, = placed_images(raw, for_reading=True)
    assert value in use[-1]
    changed = raw.replace("~", "")
    assert table_signature_counts(raw) != table_signature_counts(changed)
    assert not _preserves_document(raw, changed, None, protected=True)


@pytest.mark.parametrize(("value", "visible"), [
    ("1~2~~3~4", "12~~34"),
    ("1~~2~3~~4", "12~34"),
    ("1~2~~3~4~5", "12~~34~5"),
    ("1~2~~3~~4~5", "12345"),
    ("1~😀~4", "1😀4"),
    ("1***2~*3*5", "1**2~3*5"),
])
@pytest.mark.parametrize("wrap", ["{}", "![{}](images/a.png)", "[{}](/guide)"])
def test_mixed_markers_keep_rendered_value(
    value: str, visible: str, wrap: str,
) -> None:
    def table(content: str) -> str:
        return "|A|B|\n|---|---|\n|甲|" + wrap.format(content) + "|"

    def literal(content: str) -> str:
        return table(content.replace("~", "&#126;").replace("*", "&#42;"))

    source, same, other = table(value), literal(visible), literal(value)
    assert table_signature_counts(source) == table_signature_counts(same)
    assert table_signature_counts(source) != table_signature_counts(other)
    for protected in (False, True):
        assert _preserves_document(source, same, None, protected=protected)
        assert not _preserves_document(source, other, None, protected=protected)


@pytest.mark.parametrize("layout", [
    "<table><tr><td>\n\n{}\n\n</td></tr></table>",
    "<table><caption>\n\n{}\n\n</caption><tr><td>甲</table>",
])
def test_task_state_is_part_of_the_table_record(layout: str) -> None:
    def task(mark: str) -> str:
        return layout.format(f"- [{mark}] 12 mg") + "\n\n[x]: images/b.png"

    checked, same, empty = task("x"), task("X"), task(" ")
    assert table_signature_counts(checked) != table_signature_counts(empty)
    assert table_signature_counts(checked) == table_signature_counts(same)
    for protected in (False, True):
        assert not _preserves_document(checked, empty, ["p"], protected=protected)
        assert _preserves_document(checked, same, ["p"], protected=protected)
    assert not _preserves_protected_records("- [x] 12 mg", "- [ ] 12 mg")


@pytest.mark.parametrize("layout", [
    "|A|B|\n|---|---|\n|甲|{}|",
    "<table><tr><td>\n\n{}\n\n</td></table>",
    "<table><caption>\n\n{}\n\n</caption><tr><td>甲</table>",
])
@pytest.mark.parametrize(("prefix", "value", "expected", "other"), [
    ("![*a*](images/a.png)", "1~2*3~4*5", "1~23~45", "12*34*5"),
    ("[_a_][q]", "1~2*3~4*5", "1~23~45", "12*34*5"),
    ("![a_*][q]", "1~2*3~4*5", "1~23~45", "12*34*5"),
    ("![~a~](images/a.png)", "1*2~3*4~5", "1*23*45", "12~34~5"),
    ("[~a~](/guide)", "1*2~3*4~5", "1*23*45", "12~34~5"),
    ('![`*` &#42;](images/a.png "*")', "1~2*3~4*5", "12*34*5", "1~23~45"),
    (r"[\~](/~guide)", "1*2~3*4~5", "12~34~5", "1*23*45"),
])
def test_label_scope_registers_only_real_markers(
    layout: str, prefix: str, value: str, expected: str, other: str,
) -> None:
    def table(text: str) -> str:
        return layout.format(prefix + text) + "\n\n[q]: images/a.png"

    def literal(text: str) -> str:
        return table(text.replace("~", "&#126;").replace("*", "&#42;"))

    source, same, changed = table(value), literal(expected), literal(other)
    assert table_signature_counts(source) == table_signature_counts(same)
    assert table_signature_counts(source) != table_signature_counts(changed)
    for protected in (False, True):
        for pages in (None, ["p"]):
            assert _preserves_document(source, same, pages, protected=protected)
            assert not _preserves_document(source, changed, pages, protected=protected)


@pytest.mark.parametrize("layout", [
    "{}", "<table><tr><td>\n\n{}\n\n</td></table>",
    "<table><caption>\n\n{}\n\n</caption><tr><td>甲</table>",
])
@pytest.mark.parametrize("definition", ["", "\n\n[x]: images/b.png"])
@pytest.mark.parametrize("other", [r"\[x]", "&#91;x]", "[ ]"])
def test_task_state_cannot_be_replaced_by_text(
    layout: str, definition: str, other: str,
) -> None:
    def task(mark: str) -> str:
        return layout.format(f"- {mark} 12 mg") + definition

    source, same, changed = task("[x]"), task("[X]"), task(other)
    if layout != "{}":
        assert table_signature_counts(source) != table_signature_counts(changed)
    for protected in (False, True):
        for pages in (None, ["p"]):
            assert _preserves_document(source, same, pages, protected=protected)
            for before, after in ((source, changed), (changed, source)):
                assert not _preserves_document(
                    before, after, pages, protected=protected,
                )


def test_task_state_binds_to_its_own_first_paragraph() -> None:
    source = "- [x] 12 mg\n- [ ] 13 mg"
    changed = "- [x] 13 mg\n- [ ] 12 mg"
    for protected in (False, True):
        assert _preserves_document(
            source, source.replace("12", "**12**"), None, protected=protected,
        )
        assert not _preserves_document(source, changed, None, protected=protected)


@pytest.mark.parametrize("layout", [
    "{}", "<table><tr><td>\n\n{}\n\n</td></table>",
    "<table><caption>\n\n{}\n\n</caption><tr><td>甲</table>",
])
@pytest.mark.parametrize("value", ["12 mg", "![图](images/a.png)", "![图][q]"])
@pytest.mark.parametrize("previous", [False, True])
def test_task_state_owns_text_and_images_until_paragraph_end(
    layout: str, value: str, *, previous: bool,
) -> None:
    if previous:
        original = f"- 甲\n- [x] {value} 乙"
        moved = f"- 甲 {value}\n- [x] 乙"
    else:
        original = f"- [x] 甲 {value}\n- 乙"
        moved = f"- [x] 甲\n- {value} 乙"
    suffix = "\n\n[q]: images/a.png" if "[q]" in value else ""
    source, changed = layout.format(original) + suffix, layout.format(moved) + suffix
    if layout != "{}":
        assert table_signature_counts(source) != table_signature_counts(changed)
    for protected in (False, True):
        for pages in (None, ["p"]):
            assert not _preserves_document(source, changed, pages, protected=protected)


def test_label_scope_does_not_escape_to_the_next_cell() -> None:
    value = "1*2~3*4~5"
    template = "|图|值|\n|---|---|\n|![{}](images/a.png)|{}|"
    source = template.format(value, value)
    alt, body = "1*23*45", "12~34~5"
    expected = template.format(alt.replace("*", "&#42;"), body.replace("~", "&#126;"))
    assert table_signature_counts(source) == table_signature_counts(expected)
    use, = placed_images(source, for_reading=True)
    assert use[-1] == alt


class TestSignature:
    @pytest.mark.parametrize("alt", [
        "`@`", r"\@", "$@$", "图 ![`@`](images/n.jpg)",
    ])
    def test_physical_literal_alt(self, alt: str) -> None:
        raw = (
            "<table><tr><th>A<th>B<tr><td>甲\n\n"
            f"![{alt}](images/m.jpg) 112.8\n\n<td>乙</table>"
        )
        a, b = raw.replace("@", "&lt;/td>"), raw.replace("@", "</td>")
        assert table_signature_counts(a) != table_signature_counts(b)
        assert not _preserves_document(a, b, None, protected=True)
        assert not dedup_html_tables(a + "\n\n" + b, sim_threshold=1)[1]

    @pytest.mark.parametrize("quote", ["", "> ", "> > "])
    def test_physical_literal_escaped_entity(self, quote: str) -> None:
        def sample(value: str, *, inline: bool = True) -> str:
            sep = "\n\n" if inline else " "
            raw = (
                f"<table><tr><th>一<th>二<tr><td>甲{sep}{value} 112.8\n\n<td>乙</table>"
            )
            return "\n".join(quote + line for line in raw.splitlines())

        source, other = sample(r"\&lt;/td>"), sample(r"\</td>")
        assert table_signature_counts(source) != table_signature_counts(other)
        assert not dedup_html_tables(source + "\n\n" + other)[1]
        # 原生 HTML 块和转义过的反斜杠均不应禁止实体解码。
        for value, inline in ((r"\&lt;", False), (r"\\&lt;", True)):
            a = sample(value, inline=inline)
            assert table_signature_counts(a) == table_signature_counts(
                a.replace("&lt;", "&#60;"),
            )

    @pytest.mark.parametrize("template", [
        "<table><tr><td>\n\n{}", "<table><caption>\n\n{}</caption></table>",
        "<table><tr><td>甲\n\n乙</td></tr></table>尾{}",
    ])
    def test_physical_hidden_prose(self, template: str) -> None:
        assert not _preserves_document(
            template.format("112.8"), template.format("0"), None, protected=True,
        )

    @pytest.mark.parametrize("end", ["", "</caption>"])
    @pytest.mark.parametrize("gap", ["", "\n\n"])
    def test_caption_belongs_to_its_table(self, end: str, gap: str) -> None:
        title = f"<caption>{gap}<b>112.8</b> mg{end}"
        source = f"<table>{title}<tr><td>甲<td hidden>乙</table>"
        same = source.replace(title, "<caption>112.8 mg</caption>")
        assert table_signature_counts(source) == table_signature_counts(same)
        wrong = source.replace("112.8", "0")
        assert table_signature_counts(source) != table_signature_counts(wrong)
        for protected in (False, True):
            for pages in (None, ["a"]):
                assert _preserves_document(source, same, pages, protected=protected)
                for changed in (
                    wrong, source.replace(title, ""),
                    source.replace("<caption>", "<caption hidden>"),
                    "112.8 mg\n\n" + source.replace(title, ""),
                ):
                    assert not _preserves_document(
                        source, changed, pages, protected=protected,
                    )

    @pytest.mark.parametrize("gap", ["", "\n\n"])
    @pytest.mark.parametrize("nested", [False, True])
    @pytest.mark.parametrize("owner", ["caption", "cell"])
    def test_caption_and_cell_keep_image_roles(
        self, gap: str, *, nested: bool, owner: str,
    ) -> None:
        content = f"{gap}{{}}"
        if owner == "caption":
            content = f"<caption>{content}</caption><tr><td>甲"
        else:
            content = f"<tr><td>{content}"
        table = f"<table>{content}</table>"
        if nested:
            table = f"<table><tr><td>前{table}后</table>"
        img = '<img src="images/a.png">'
        alt = '<img alt="112.8 mg" src="images/a.png">'
        source = table.format("112.8 mg" + img)
        same = table.format("<b>112.8</b> mg" + img)
        for protected in (False, True):
            assert _preserves_document(source, same, None, protected=protected)
            for changed in (table.format(alt), table.format(img + "112.8 mg")):
                assert table_signature_counts(source) != table_signature_counts(changed)
                assert not _preserves_document(
                    source, changed, ["a"], protected=protected,
                )
        assert not _preserves_document(
            table.format(alt), table.format(img), None, protected=True,
        )

    @pytest.mark.parametrize("nested", [False, True])
    @pytest.mark.parametrize("tag", ["p", "div"])
    def test_table_block_values(self, tag: str, *, nested: bool) -> None:
        layout = "<table><tr><td>{}</table>"
        if nested:
            layout = f"<table><tr><td>前{layout}后</table>"
        source = layout.format(f"<{tag}>1</{tag}><{tag}>12.8 mg</{tag}>")
        separate, joined = layout.format("1 12.8 mg"), layout.format("112.8 mg")
        assert table_signature_counts(source) == table_signature_counts(separate)
        assert table_signature_counts(source) != table_signature_counts(joined)
        hidden = layout.format(f"1<{tag} hidden>0</{tag}>12.8 mg")
        for protected in (False, True):
            assert _preserves_document(source, separate, None, protected=protected)
            assert not _preserves_document(source, joined, None, protected=protected)
            assert _preserves_document(hidden, joined, None, protected=protected)

    @pytest.mark.parametrize("nested", [False, True])
    @pytest.mark.parametrize("end", ["", "</caption>"])
    def test_table_picture_target_keeps_its_caption_slot(
        self, end: str, *, nested: bool,
    ) -> None:
        template = (
            '<table><caption>3571<img src="{}" alt="甲">'
            '6892<img src="{}" alt="乙">' + end + '<tr><td>112.8<td hidden>0</table>'
        )
        if nested:
            template = "<table><tr><td>前" + template + "后</table>"
        src = "images/a.jpg"
        a, b = template.format(src, ""), template.format("", src)
        assert table_signature_counts(a) != table_signature_counts(b)
        for before, after in ((a, b), (b, a)):
            for protected in (False, True):
                for names in (None, ["a"]):
                    assert not _preserves_document(
                        before, after, names, protected=protected,
                    )
                    assert _preserves_document(
                        before, before.replace(src, f" {src} "), names,
                        protected=protected,
                    )

    @pytest.mark.parametrize("owner", ["caption", "cell"])
    def test_table_picture_cannot_come_from_another_table(self, owner: str) -> None:
        img = '<img src="images/a.jpg" alt="表图">'
        caption = "3571" + (img if owner == "caption" else "")
        cell = "112.8" + (img if owner == "cell" else "")
        source = f"<table><caption>{caption}<tr><td>{cell}<td hidden>0</table>"
        extra = source.replace("3571", "6892").replace("112.8", "365.2")
        wrong = extra + source.replace("images/a.jpg", "")
        assert table_signature_counts(source) - table_signature_counts(wrong)
        for protected in (False, True):
            for names in (None, ["a"]):
                assert not _preserves_document(
                    source, wrong, names, protected=protected,
                )
            assert _preserves_document(
                source, extra.replace("images/a.jpg", "") + source,
                None, protected=protected,
            )

    @pytest.mark.parametrize("tag", ["caption", "td"])
    def test_table_picture_reference_in_html(self, tag: str) -> None:
        start = "<caption>" if tag == "caption" else "<tr><td>"
        end = "</caption><tr>" if tag == "caption" else ""
        table = f"<table>{start}\n\n![图][x]\n\n{end}<td>1<td>2<td>3</table>\n\n"
        source = table + "[x]: images/a.png"
        other = source.replace("a.png", "b.png")
        assert table_signature_counts(source) != table_signature_counts(other)
        assert table_signature_counts(source) == table_signature_counts(
            source.replace("[x]", "[y]"),
        )
        assert not _preserves_document(source, other, None, protected=False)
        if tag == "caption":
            extra = table + table.replace("[x]", "[y]") + "[x]: <>\n[y]: images/a.png"
            candidate, removed = dedup_html_tables(extra)
            assert removed
            assert table_signature_counts(source) - table_signature_counts(candidate)

    def test_table_picture_markdown_destination(self) -> None:
        md = "|A|B|\n|---|---|\n|![图][x]|112.8|\n\n[x]: images/a.jpg"
        html = (
            '<table><tr><th>A<th>B<tr><td><img src="images/a.jpg" alt="图">'
            '<td>112.8</table>'
        )
        assert table_signature_counts(md) == table_signature_counts(html)
        assert table_signature_counts(md) != table_signature_counts(
            md.replace("a.jpg", "z.jpg")
        )

    def test_caption_visibility_and_ownership(self) -> None:
        a = "<table><caption>甲<span hidden>0</span><tr><td>1</table>"
        b = "<table><caption>乙<tr><td>2</table>"
        source = a + b
        swap = a.replace("甲", "乙") + b.replace("乙", "甲")
        assert table_signature_counts(source) != table_signature_counts(swap)
        assert not _preserves_document(source, swap, None, protected=True)
        hidden = source.replace("0", "9")
        assert _preserves_document(source, hidden, None, protected=False)
        assert table_signature_counts(source) != table_signature_counts(hidden)
        grouped = a.replace("甲", "<p>1</p>2")
        assert not _preserves_document(
            grouped, a.replace("甲", "12"), None, protected=False,
        )

    @pytest.mark.parametrize("literal", [
        "`@`", "~~~\n@\n~~~", "$$\n@\n$$", "$@$",
    ])
    def test_physical_literal_entity(self, literal: str) -> None:
        def sample(value: str) -> str:
            code = literal.replace("@", value)
            return (
                f"<table><tr><th>A<th>B<tr><td>甲\n\n{code}\n\n"
                "112.8\n\n<td hidden>0</table>"
            )

        source, other = sample("</td>"), sample("&lt;/td>")
        assert table_signature_counts(source) != table_signature_counts(other)
        assert not dedup_html_tables(source + "\n\n" + other)[1]

    @pytest.mark.parametrize("value", ["112.8", '<img src="images/a.png">'])
    def test_physical_hidden_multiline(self, value: str) -> None:
        start = f"<table><tr><td>\n\n{value}"
        short = start + "<td hidden>0</table>"
        full = start + "</td><td hidden>0</td></tr></table>"
        for protected in (False, True):
            for a, b in ((short, full), (full, short)):
                assert _preserves_document(a, b, None, protected=protected)
                assert not _preserves_document(
                    a, b.replace(value, "0"), None, protected=protected,
                )
                assert not _preserves_document(
                    f"112.8\n\n{a}", b, None, protected=protected,
                )

    @pytest.mark.parametrize("explicit", [False, True])
    @pytest.mark.parametrize("value", ["112.8", '<img src="images/a.png">'])
    @pytest.mark.parametrize("layout", ["cell", "row", "nested", "span"])
    def test_physical_hidden_grid(
        self, value: str, layout: str, explicit: bool,
    ) -> None:
        """隐藏格及行保留位置。不能仅比较过滤后的可见记录。"""
        def sample(swap: bool, explicit: bool) -> str:
            a, b = f"<td>{value}</td>", "<td hidden>0</td>"
            if layout == "row":
                a, b = f"<tr>{a}</tr>", "<tr hidden><td>0</td></tr>"
            if layout == "span":
                b = '<td colspan="2" hidden>0</td>'
            body = b + a if swap else a + b
            if layout != "row":
                body = f"<tr>{body}</tr>"
            if layout == "nested":
                body = f"<tr><td><table>{body}</table></td></tr>"
            if not explicit:
                body = body.replace("</td>", "").replace("</tr>", "")
            return f"<table><tr><th>A</th><th>B</th></tr>{body}</table>"

        source = sample(False, explicit)
        for protected in (False, True):
            for pages in (None, ["a"]):
                for swap in (False, True):
                    assert _preserves_document(
                        source, sample(swap, not explicit), pages, protected=protected,
                    ) is not swap

    @pytest.mark.parametrize("literal", ["`</td>`", r"\</td>", "`<td>`"])
    def test_physical_literal_signature(self, literal: str) -> None:
        head = f"<table><tr><td>甲\n\n{literal} "
        tail = "\n\n<td>乙</table>"
        assert table_signature_counts(head + "0" + tail) != table_signature_counts(
            head + "112.8" + tail,
        )

    @pytest.mark.parametrize("prefix", ["> ", "> > ", "  > "])
    @pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
    def test_implicit_quoted_cells_keep_comparison(
        self, prefix: str, newline: str,
    ) -> None:
        rows = ["<table>", "<tr><td>112.8", "", "<td>值", "> 3", "</table>"]
        source = newline.join(prefix + row for row in rows)
        explicit = "<table><tr><td>112.8</td><td>值 &gt; 3</td></tr></table>"
        expected = table_signature_counts(explicit)
        assert table_signature_counts(source) == expected
        assert table_signature_counts(newline.join(rows)) == expected

    @pytest.mark.parametrize("nested", [True, False])
    @pytest.mark.parametrize("omit", [True, False])
    def test_implicit_table_image_keeps_cell(self, nested: bool, omit: bool) -> None:
        def pair(first: str, second: str, *, short: bool) -> str:
            table = f"<table><tr><td>{first}</td><td>{second}</td></tr></table>"
            if nested:
                table = f"<table><tr><td>前{table}后</td></tr></table>"
            return table.replace("</td>", "").replace("</tr>", "") if short else table

        img = '<img src="images/a.png">'
        a = pair(img, "", short=omit)
        b = pair("", img, short=omit)
        same = pair(img, "", short=not omit)
        for protected in (False, True):
            for names in (None, {"p1"}):
                assert _preserves_document(a, same, names, protected=protected)
                assert not _preserves_document(a, b, names, protected=protected)

    @pytest.mark.parametrize("omit", [False, True])
    @pytest.mark.parametrize("replacement", [
        "12 3</td><td>", "12</td></tr><tr><td>3", '12</td><td colspan="2">3',
    ])
    def test_implicit_nested_boundaries(self, omit: bool, replacement: str) -> None:
        source = (
            "<table><tr><td>前<table><tr><td>12</td><td>3</td></tr></table>后"
            "</td></tr></table>"
        )
        output = source.replace("12</td><td>3", replacement)
        if omit:
            source, output = (
                s.replace("</td>", "").replace("</tr>", "") for s in (source, output)
            )
        assert table_signature_counts(source) != table_signature_counts(output)
        for protected in (False, True):
            for names in (None, {"p1"}):
                assert not _preserves_document(
                    source, output, names, protected=protected,
                )

    def test_implicit_cells_distinguish_measurements(self) -> None:
        def sample(value: str) -> str:
            row = f"<td>甲</td><td>一</td><td>二</td><td>{value}"
            return f"<table><tr>{row}</tr></table>"

        source = sample("112.8") + "\n\n" + sample("0")
        explicit = source.replace("</tr>", "</td></tr>")
        assert _table_signature(sample("112.8")) == "甲 | 一 | 二 | 112.8"
        assert table_signature_counts(source) == table_signature_counts(explicit)
        assert len(table_signature_counts(source)) == 2
        assert dedup_html_tables(source) == (source, [])
        assert _preserves_protected_records(source, explicit)
        assert not _preserves_protected_records(source, source.replace("112.8", "0"))

    def test_implicit_rows_keep_nested_text_and_spans(self) -> None:
        explicit = (
            '<table><thead><tr><th colspan="2">记录</th></tr></thead>'
            '<tbody><tr><td>前<table><tr><td>1</td><td>2</td></tr></table>后</td>'
            '<td>3</td></tr><tr><td></td><td>4</td></tr></tbody></table>'
        )
        short = explicit
        for tag in ("td", "th", "tr", "thead", "tbody"):
            short = short.replace(f"</{tag}>", "")
        assert _table_signature(short) == "记录 | 前 1 2 后 | 3 | 4"
        assert table_signature_counts(short) == table_signature_counts(explicit)
        assert _preserves_protected_records(short, explicit)
        assert not _preserves_protected_records(short, short.replace("<td>2", "<td>0"))

    def test_signature_strips_html_and_whitespace(self) -> None:
        t = "<table><tr><td>  A  </td><td>B</td></tr></table>"
        assert _table_signature(t) == "A | B"

    def test_signature_ignores_attributes(self) -> None:
        t1 = "<table border=1><tr><td>X</td></tr></table>"
        t2 = '<table border=1 style="x"><tr style="y"><td>X</td></tr></table>'
        assert _table_signature(t1) == _table_signature(t2)


class TestRecordPreservation:
    def test_markdown_and_html_have_same_visible_cells(self) -> None:
        md = (
            "| **Name** | Value |\n| --- | --- |\n"
            "| a\\|b | [x & y](https://example.test) |"
        )
        html = (
            "<table><tr><th>Name</th><th>Value</th></tr>"
            "<tr><td>a|b</td><td>x &amp; y</td></tr></table>"
        )
        assert table_signature_counts(md) == table_signature_counts(html)
        assert _preserves_protected_records(md, html)
        assert _preserves_protected_records(html, md)

    def test_code_examples_cannot_replace_tables(self) -> None:
        table = "| Name | Value |\n| --- | --- |\n| A | 5 |"
        html = "<table><tr><td>Source</td></tr></table>"
        source = f"{table}\n\n{html}"
        fenced = f"```markdown\n{source}\n```"
        assert not table_signature_counts(fenced)
        assert not _preserves_protected_records(source, fenced)

    def test_reference_link_cells_keep_document_definition_context(self) -> None:
        md = (
            "| [Name][topic] | Value |\n| --- | --- |\n| A | 5 |\n\n"
            "[topic]: /guide\n"
        )
        html = (
            "<table><tr><td>Name</td><td>Value</td></tr>"
            "<tr><td>A</td><td>5</td></tr></table>"
        )
        assert _preserves_protected_records(md, html)

    def test_duplicates_rows_and_empty_cells_are_preserved(self) -> None:
        table = "| A | B |\n| --- | --- |\n| x | |\n| y | z |"
        source = f"{table}\n\n{table}"
        assert sum(table_signature_counts(source).values()) == 2
        assert not _preserves_protected_records(source, table)
        assert not _preserves_protected_records(table, table.replace("| y | z |", ""))
        assert _preserves_protected_records(table, table.replace("| x | |", "| x |"))
        assert not _preserves_protected_records(
            table, table.replace("| x | |", "| | x |"),
        )

    def test_html_spans_and_row_boundaries_are_protected(self) -> None:
        table = '<table><tr><td colspan="2">A</td></tr><tr><td>B</td></tr></table>'
        assert not _preserves_protected_records(
            table, table.replace(' colspan="2"', ""),
        )
        assert not _preserves_protected_records(
            table, table.replace("</tr><tr>", ""),
        )


class TestDedupBasic:
    def test_wrapped_and_adjacent_display_tables_ignore_source_code(self) -> None:
        table = _table(["A", "B", "C"])
        example = f"~~~html\n{table}\n~~~"
        display = f"<div>{table}{table}</div>"
        out, removed = dedup_html_tables(f"{display}\n\n{example}")
        assert out == f"<div>{table}\n\n</div>\n\n{example}"
        assert len(removed) == 1

    def test_no_tables_returns_unchanged(self) -> None:
        md = "## A\n正文\n## B"
        out, removed = dedup_html_tables(md)
        assert out == md
        assert removed == []

    def test_single_table_no_dedup(self) -> None:
        md = f"## A\n{_table(['x', 'y'], ['a', 'b'])}\n## B"
        out, removed = dedup_html_tables(md)
        assert out == md
        assert removed == []

    def test_two_identical_tables_keeps_one(self) -> None:
        t = _table(
            ["类", "配置", "功能"],
            ["设备", "GPIO", "支持"],
            ["设备", "I2C", "支持"],
            ["设备", "MTD", "支持"],
        )
        md = f"前文\n{t}\n中间正文\n{t}\n后文"
        out, removed = dedup_html_tables(md)
        assert out.count("<table") == 1
        assert len(removed) == 1
        assert removed[0]["kept_cells"] == removed[0]["removed_cells"]
        assert "中间正文" in out
        assert "前文" in out
        assert "后文" in out

    def test_keeps_longer_version(self) -> None:
        """两表 sig 高度相似但一个更完整 → 保留长的。"""
        short = _table(["类", "配置"], ["A", "1"], ["B", "2"])
        long = _table(
            ["类", "配置"],
            ["A", "1"], ["B", "2"], ["C", "3"], ["D", "4"], ["E", "5"],
        )
        md = f"前\n{short}\n中\n{long}\n后"
        out, removed = dedup_html_tables(md, sim_threshold=0.5)
        assert out.count("<table") == 1
        # 应保留 long
        assert "E" in out
        kept_cells = removed[0]["kept_cells"]
        removed_cells = removed[0]["removed_cells"]
        assert isinstance(kept_cells, int)
        assert isinstance(removed_cells, int)
        assert kept_cells > removed_cells

    def test_three_identical_keeps_one(self) -> None:
        """三个完全相同 → 删两个，保留一个（首现）。"""
        t = _table(
            ["x", "y", "z"], ["a", "b", "c"],
            ["d", "e", "f"], ["g", "h", "i"],
        )
        md = f"前\n{t}\n中1\n{t}\n中2\n{t}\n后"
        out, removed = dedup_html_tables(md)
        assert out.count("<table") == 1
        assert len(removed) == 2

    def test_different_tables_kept(self) -> None:
        """两个内容明显不同的表都应保留。"""
        t1 = _table(
            ["命令", "说明"], ["ls", "list"], ["cd", "change"],
            ["rm", "remove"], ["cp", "copy"],
        )
        t2 = _table(
            ["寄存器", "地址"], ["UART", "0x100"], ["GPIO", "0x200"],
            ["I2C", "0x300"], ["SPI", "0x400"],
        )
        md = f"前\n{t1}\n中\n{t2}\n后"
        out, removed = dedup_html_tables(md)
        assert out.count("<table") == 2
        assert removed == []

    def test_short_tables_skipped(self) -> None:
        """单元格数 < min_cells 的小表跳过去重（误判风险高）。"""
        tiny = "<table><tr><td>A</td></tr></table>"
        md = f"a\n{tiny}\nb\n{tiny}\nc"
        out, removed = dedup_html_tables(md, min_cells=3)
        # 都保留
        assert out.count("<table") == 2
        assert removed == []


class TestSpacingAfterRemoval:
    def test_paragraph_separator_preserved(self) -> None:
        """删除一张表后前后段落保留 1 个空行分隔。"""
        t = _table(["x", "y"], ["a", "b"], ["c", "d"], ["e", "f"])
        md = f"段落 A\n\n{t}\n\n段落 B\n\n{t}\n\n段落 C"
        out, _ = dedup_html_tables(md)
        # 两段相邻不能粘连
        assert "段落 BC" not in out
        assert "段落 B" in out
        assert "段落 C" in out
        # 没有 3 个连续空行
        assert "\n\n\n\n" not in out

    def test_no_orphan_blank_lines(self) -> None:
        """删除后不产生连续 ≥3 空行。"""
        t = _table(["a", "b"], ["c", "d"], ["e", "f"], ["g", "h"])
        md = f"前\n\n{t}\n\n{t}\n\n后"
        out, _ = dedup_html_tables(md)
        assert "\n\n\n\n" not in out


class TestRealWorldUBootCase:
    def test_uboot_repeated_config_table(self) -> None:
        """复现 U-Boot 实测：4 份 23 行的"类|配置|功能"表连续重复。"""
        rows = [["类", "配置", "功能"]]
        rows.append(["设备管理", "CONFIG_DM_GPIO", "支持GPIO设备模型"])
        rows.append(["设备管理", "CONFIG_DM_I2C", "支持I2C总线设备模型"])
        rows.append(["设备管理", "CONFIG_DM_MTD", "支持MTD设备模型"])
        rows.append(["设备管理", "CONFIG_DM_VIDEO", "支持视频设备模型"])
        rows.append(["设备管理", "CONFIG_DM_SPI", "支持SPI设备模型"])
        big_table = _table(*rows)
        # 4 份完全相同 + 中间穿插少量正文
        md = (
            "## 配置说明\n"
            f"{big_table}\n\n"
            "正文一\n\n"
            f"{big_table}\n\n"
            "正文二\n\n"
            f"{big_table}\n\n"
            "正文三\n\n"
            f"{big_table}\n\n"
            "## 后续\n"
        )
        out, removed = dedup_html_tables(md)
        assert out.count("<table") == 1
        assert len(removed) == 3
        # 正文不应被吃
        assert "正文一" in out
        assert "正文二" in out
        assert "正文三" in out
        # 标题保留
        assert "## 配置说明" in out
        assert "## 后续" in out
