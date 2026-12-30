# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""验证普通段落的来源次数和阅读顺序。"""

import pytest

from docrestore.output.markdown_refs import preserves_crop_bindings, reading_markup
from docrestore.processing.record_preservation import (
    preserves_distinct_record_fields,
    preserves_page_positions,
    preserves_plain_records,
    preserves_prose_paragraphs,
    preserves_tables_and_images,
)


@pytest.mark.parametrize("content", [
    "![图](images/0.png)", "| A | B |\n|---|---|\n| 1 | 2 |",
    "<table><tr><td>读数</td></tr></table>",
])
def test_math_examples_do_not_replace_factual_records(content: str) -> None:
    table = "<table><tr><td>表</td></tr></table>"
    before = f"{table}\n{content}\n\n尾段"
    assert preserves_plain_records(before, before.replace("尾段", "**尾段**"))
    assert not preserves_plain_records(before, before.replace(content, ""))
    example = before.replace(content, f"$$\n\n{content}\n\n$$")
    assert not preserves_plain_records(before, example)
    assert preserves_tables_and_images(example, example.replace(content, "示例"))


@pytest.mark.parametrize("gap", ["\n", "\n\n"])
def test_display_formula_remains_a_record_after_a_table(gap: str) -> None:
    table = "<table><tr><td>表</td></tr></table>"
    formula = "$$\na+b\n\n=c\n$$"
    before = table + gap + formula + "\n\n尾段"
    for check in (preserves_plain_records, preserves_prose_paragraphs):
        assert not check(before, before.replace(formula, ""))
        assert check(before, before.replace("尾段", "**尾段**"))


def test_inline_separator_does_not_hide_a_record_moving_to_another_page() -> None:
    first = "<!-- page: a -->\n"
    second = "<!-- page: b -->\n"
    record = "样本\u2028数值"
    before = first + "样本\n数值\n" + second + record + "\n尾段"
    moved = first + "样本\n数值\n" + record + "\n" + second + "尾段"
    assert not preserves_page_positions(before, moved)
    assert preserves_page_positions(before, before.replace("尾段", "**尾段**"))


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        ("**共同标题**\n第一组", "共同标题\n第二组", True),
        ("共同标题\n**第一组**", "共同标题\n**第二组**", True),
        ("共同标题", "**共同标题**\n**第一组**\n第二组", False),
        ("共同标题\n第二组", "**共同标题**\n第一组", False),
    ],
)
def test_page_positions_distinguish_moved_lines_from_formatting(
    first: str, second: str, *, expected: bool,
) -> None:
    template = "<!-- page: one -->\n{}\n<!-- page: two -->\n{}"
    source = template.format("共同标题\n第一组", "**共同标题**\n第二组")
    assert preserves_page_positions(source, template.format(first, second)) is expected


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("**First record.**\n\nSecond record.\n\nFirst record.", True),
        ("First record.\n\nSecond record.", False),
        ("First record.\n\nFirst record.\n\nSecond record.", False),
        ("First record.\n\nSecond record.\n\n```\nFirst record.\n```", False),
        ("First record.\n\nSecond record.\n\n# First record.", False),
        ("First record.\n\nSecond record.\n\n<span hidden>First record.</span>", False),
        ("First record.\n\nSecond record.\n\n<div hidden>\n\nFirst record.\n\n</div>",
         False),
        ("First record.\n\nSecond record.\n\n<div style='display:none'>\n\n"
         "First record.\n\n</div>", False),
        ("First record.\n\nSecond record.\n\n<details>\n\nFirst record.\n\n</details>",
         False),
        ("First record.\n\nSecond record.\n\n![First record.](image.png)", False),
        ("First record.\n\nSecond record.\n\n`First record.`", False),
    ],
)
def test_paragraph_occurrences_and_formatting(output: str, *, expected: bool) -> None:
    source = "First record.\n\nSecond record.\n\nFirst record."
    assert preserves_prose_paragraphs(source, output) is expected


def test_unchanged_inline_code_can_coexist_with_new_formatting() -> None:
    source = "Run `command` now.\n\nOriginal text."
    output = "Run `command` now.\n\n**Original text.**"
    assert preserves_prose_paragraphs(source, output)


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("## Log\n\n**Contact:** 1001\n\n改写的普通正文。\n\n"
         "## Log\n\nContact：1002", True),
        ("## Log\n\nContact: 1001\n\n## Log\n\n其他正文。", False),
        ("## Log\n\nContact: 1001\n\nContact: 1002\n\n## Log\n\n其他正文。", False),
        ("## Log\n\nContact: 1002\n\n## Log\n\nContact: 1001", False),
        ("## Log\n\nContact: 1001\n\n## Log\n\n"
         "<div hidden>\n\nContact: 1002\n\n</div>", False),
        ("## Log\n\nContact: 1001\n\n<div hidden>\n\n## Log\n\n</div>\n\n"
         "Contact: 1002\n\n## Log\n\n其他正文。", False),
        ("## Log\n\nContact: 1001\n\n## Log\n\n```\nContact: 1002\n```", False),
        ("## Log\n\nContact: 1001\n\n## Log\n\n![Contact: 1002](image.png)", False),
    ],
)
def test_distinct_fields_preserve_value_section_and_order(
    output: str, *, expected: bool,
) -> None:
    source = "## Log\n\nContact: 1001\n\n原文。\n\n## Log\n\nContact: 1002"
    assert preserves_distinct_record_fields(source, output) is expected


def test_unconflicted_fields_do_not_block_normal_refinement() -> None:
    source = "## Log\n\nContact: 1001\n\n原文。"
    output = "## Log\n\nContact: 1002\n\n改写后的正文。"
    assert preserves_distinct_record_fields(source, output)


def test_distinct_fields_without_headings_keep_occurrence_order() -> None:
    source = "Contact: 1001\n\nContact: 1002"
    assert preserves_distinct_record_fields(source, source)
    assert not preserves_distinct_record_fields(
        source, "Contact: 1002\n\nContact: 1001",
    )


@pytest.mark.parametrize("prefix", ["", "Contact:\n"])
def test_repeated_section_keeps_its_unlabelled_or_wrapped_value(prefix: str) -> None:
    values = [prefix + value for value in ("Station A", "Station B")]
    def doc(first: str, second: str) -> str:
        return "\n\n".join(f"## Entry\n\nShared text.\n\n{v}" for v in (first, second))

    source = doc(*values)
    revised = source.replace("Shared text.", "New text.")
    assert preserves_distinct_record_fields(source, revised)
    assert not preserves_distinct_record_fields(source, doc(*reversed(values)))
    assert not preserves_distinct_record_fields(source, doc(values[0], ""))
    assert not preserves_prose_paragraphs(source, doc("\n\n".join(values), ""))


def test_wrapped_fields_without_sections() -> None:
    source = "Sensor:\nOne\n\nSensor:\nTwo"
    assert preserves_distinct_record_fields(source, source.replace(":\n", ": "))
    assert not preserves_distinct_record_fields(source, source.replace("Two", "One"))


@pytest.mark.parametrize(("left", "right"), [
    ("<span hidden>", "</span>"), ("<strong hidden>", "</strong>"),
    ('<span style="display:none">', "</span>"), ("<code>", "</code>"),
    ("<span aria-hidden=true>", "</span>"), ("<details>", "</details>"),
])
@pytest.mark.parametrize("br", ["\n", "  \r\n", "\\\n"])
def test_record_scope_preserves_the_context_of_field_lines(
    left: str, right: str, br: str,
) -> None:
    source = f"Name: 1{br}Name: 2"
    hidden = f"Name: 1{left}{br}Name: 2{right}"
    for check in (preserves_plain_records, preserves_prose_paragraphs):
        assert not check(source, hidden)
        assert check(source, f"**Name: 1**{br}**Name: 2**")


@pytest.mark.parametrize("gap", ["\n", "\r\n"])
def test_record_scope_keeps_visible_fields_on_both_sides(gap: str) -> None:
    hidden = f"<span hidden>{gap}Name: 3{gap}</span>"
    source = f"Name: 1{gap}{hidden}Name: 2"
    same = f"Name: 1{gap}{hidden}**Name: 2**"
    assert preserves_plain_records(source, same)
    assert not preserves_plain_records(source, same.replace("2", "3"))
    assert not preserves_plain_records(source, same.replace("2", "1"))
    assert preserves_prose_paragraphs(source, same)
    assert not preserves_prose_paragraphs(source, same.replace("3", "4"))


@pytest.mark.parametrize("tag", ["strong", "a", "em", "code"])
def test_record_scope_splits_visible_paragraphs_and_image_positions(tag: str) -> None:
    source = f"前<{tag} hidden>密\n\n字</{tag}>尾\n\n![图](images/a.png)"
    formatted = source.replace("前", "**前**").replace("尾", "**尾**")
    moved = source.replace("尾\n\n", "") + "\n\n尾"
    for check in (preserves_plain_records, preserves_prose_paragraphs):
        assert check(source, formatted)
        assert check(formatted, source)
    assert not preserves_tables_and_images(source, moved)
    assert not preserves_tables_and_images(moved, source)
    assert not preserves_plain_records(source, moved)
    assert not preserves_prose_paragraphs(source, formatted.replace(" hidden", ""))
    assert not preserves_prose_paragraphs(source, formatted.replace("字", ""))


@pytest.mark.parametrize("prefix", ["前", "前\r\n\r\n> 前", "前\n\n- 前"])
def test_record_scope_matches_optional_closing_to_the_same_runs(prefix: str) -> None:
    image = '<img src="images/a.png" alt="内">'
    source = f"{prefix}<p hidden>甲\n\n{image}\n乙\n\n尾![外](images/a.png)"
    explicit = source.replace("甲", "甲</p>").replace("前", "**前**")
    for check in (preserves_plain_records, preserves_prose_paragraphs):
        assert check(source, explicit)
        assert check(explicit, source)
    assert not preserves_prose_paragraphs(source, explicit.replace("甲", "乙"))
    assert not preserves_prose_paragraphs(source, explicit.replace(" hidden", ""))
    assert not preserves_prose_paragraphs(source, explicit.replace("甲", ""))


@pytest.mark.parametrize("value", ["`甲`", "<span hidden>甲</span>", "<code>甲</code>"])
def test_record_scope_does_not_promote_excluded_text(value: str) -> None:
    source = f"前{value}尾"
    assert preserves_prose_paragraphs(source, f"**前**{value}尾")
    for changed in ("前甲尾", "前尾", f"前尾{value}"):
        assert not preserves_prose_paragraphs(source, changed)
        assert not preserves_prose_paragraphs(changed, source)


@pytest.mark.parametrize("pattern", [
    "`{}`", "前 <code>{}</code>", '<span class="label">{}</span>',
    '<span style="display:block">{}</span>', "<span hidden>{}</span>",
    "前<span hidden>{}</span>",
])
def test_record_scope_counts_source_and_visible_rows_separately(pattern: str) -> None:
    first, second = (pattern.format(x) for x in ("一", "二"))
    source = f"{first}\n\n{second}"
    assert not preserves_plain_records(source, first)
    assert not preserves_plain_records(source, f"{first}\n\n{first}")
    assert not preserves_plain_records(source, f"{second}\n\n{first}")
    assert preserves_plain_records(source, source + "\n\n尾")


@pytest.mark.parametrize("extra", [
    "读数一\n\n读数一<span hidden>二</span>",
    "读数二<span hidden>一</span>\n\n读数一",
])
def test_record_scope_extra_hidden_text_cannot_supply_distinct_rows(extra: str) -> None:
    assert not preserves_plain_records("读数一\n\n读数二", extra)


@pytest.mark.parametrize("node", [
    "<span hidden>密</span>", "<span hidden> </span>",
    '<span style="display:none">密</span>', "<code>7</code>", "`7`",
])
@pytest.mark.parametrize("before", [False, True])
def test_record_scope_whitespace_separates_readings(node: str, *, before: bool) -> None:
    text = f"读数 12{node}34 mg"
    separated = text.replace(node, (" " + node) if before else (node + " "))
    assert not preserves_prose_paragraphs(text, separated)
    assert not preserves_prose_paragraphs(separated, text)
    assert preserves_prose_paragraphs(
        separated, separated.replace("12 ", "12  ").replace(" 34", "  34"),
    )


@pytest.mark.parametrize("fmt", ["`{}`", "<code>{}</code>"])
@pytest.mark.parametrize("prefix", ["读数 ", "Name: "])
def test_record_scope_keeps_code_values_with_shared_prefix(
    fmt: str, prefix: str,
) -> None:
    first, second = (prefix + fmt.format(n) for n in (1, 2))
    original = f"{first}\n\n{second}"
    for wrong in (prefix, prefix + fmt.format(3), prefix + fmt.format(1)):
        assert not preserves_plain_records(original, f"{first}\n\n{wrong}")
    for right in (second + "（补充）", f"{prefix}**{fmt.format(2)}**"):
        assert preserves_plain_records(original, f"{first}\n\n{right}")


@pytest.mark.parametrize("title", [
    "## <span hidden>批次</span>", '## <span style="display:none">批次</span>',
    "## 批<span hidden>次</span>",
])
def test_record_scope_visible_headings_define_sections(title: str) -> None:
    first = "## 批次\n\nName: 1\n\n"
    source = first + "## 批次\n\nName: 2"
    wrong = first + title + "\n\nName: 2"
    same = first + "### **批次**<span hidden>备注</span>\n\nName: 2"
    for check in (preserves_plain_records, preserves_prose_paragraphs):
        assert not check(source, wrong)
        assert check(source, same)


@pytest.mark.parametrize(("first", "second"), [
    ("## 批次<span hidden>甲</span>", "## 批次<span hidden>乙</span>"),
    ("前<strong hidden>密\n\n## 字</strong>批次", "## 批次"),
    ("## 批次", "## <code>批次</code>"),
])
def test_record_scope_same_visible_section_keeps_different_rows(
    first: str, second: str,
) -> None:
    source = f"{first}\n\n读数一\n\n{second}\n\n读数二"
    assert not preserves_plain_records(source, source.replace("二", "一"))
    assert preserves_plain_records(source, source.replace("读数二", "**读数二**"))


@pytest.mark.parametrize("tag", ["<code>{}</code>", "<span hidden>{}</span>"])
@pytest.mark.parametrize("gap", ["", "![图](images/a.png)", "![图][图　例]"])
def test_record_scope_separates_same_kind_occurrences(tag: str, gap: str) -> None:
    def pair(left: str, right: str) -> str:
        body = tag.format(left) + gap + tag.format(right)
        return f"读数 {body}\n\n[图　例]: images/a.png"

    for check in (preserves_plain_records, preserves_prose_paragraphs):
        assert not check(pair("1", "11"), pair("11", "1"))
        assert not check(pair("1", "23"), pair("12", "3"))
        assert check(pair("1", "23"), pair("1", "23").replace("读数", "**读数**"))


@pytest.mark.parametrize("template", ["<span hidden>{}</span>", "`{}`"])
def test_record_scope_binds_remarks_and_visible_anchors_to_one_row(
    template: str,
) -> None:
    def pair(names: str, notes: str) -> str:
        return "\n\n".join(
            f"第{name}站" + template.format(note)
            for name, note in zip(names, notes, strict=True)
        )

    original = pair("一二", "甲乙")
    for check in (preserves_plain_records, preserves_prose_paragraphs):
        assert not check(original, pair("二一", "甲乙"))
        assert not check(original, pair("一二", "乙甲"))
        assert not check(original, pair("二一", "乙甲"))
        assert check(original, pair("一二", "甲乙").replace("一", "**一**"))
    assert preserves_plain_records(original, original.replace("第二站", "新说明"))


@pytest.mark.parametrize(("left", "right"), [
    ("hidden class=x", "class=x hidden"), ("hidden", "hidden=''"),
    ("style='display:none' lang=zh", "lang=zh style='display:none'"),
    ("class=x hidden", "class=x hidden class=y"),
])
def test_record_scope_compares_effective_html_attributes(left: str, right: str) -> None:
    def doc(attrs: str) -> str:
        return f"前<span {attrs}>密</span>后"

    for check in (preserves_plain_records, preserves_prose_paragraphs):
        assert check(doc(left), doc(right))
        assert check(doc(right), doc(left))
        assert not check(doc(left), doc(right).replace("密", "异"))
        assert not check(doc(left), doc(""))
        assert not check(doc('style="display:none" style="display:block"'),
                         doc('style="display:block" style="display:none"'))


def test_tables_and_images_keep_mixed_reading_order_and_same_title_occurrence() -> None:
    table = "| Item |\n| --- |\n| Volt |"
    html = "<table><tr><th>Item</th></tr><tr><td>Volt</td></tr></table>"
    figure = "![plot][curve]"
    ref = "[curve]: page_OCR/images/1.png"
    header = "## Test"
    source = "\n\n".join([header, table, figure, header, table, ref])
    reformatted = source.replace(table, html).replace("##", "###")
    assert preserves_tables_and_images(source, reformatted)
    for blocks in ([header, figure, table, header, table],
                   [header, table, header, figure, table],
                   [header, table, header, table, f"`{figure}`"]):
        assert not preserves_tables_and_images(source, "\n\n".join([*blocks, ref]))


@pytest.mark.parametrize("image", [
    '<img src=" images/a.png ">', '<img src="images/a.png" SRC="images/other.png">',
])
def test_preserves_visible_html_image(image: str) -> None:
    assert preserves_tables_and_images(image, "![图](images/a.png)")
    assert not preserves_tables_and_images(image, "![图](images/other.png)")


@pytest.mark.parametrize(("parent", "tag", "end"), [
    ("<ul>", "li", "</ul>"),
    ("<table><tr>", "td", "</tr></table>"),
    ("<div>", "p", "</div>"),
    ("<dl>", "dd", "</dl>"),
])
def test_implicit_sibling_keeps_visible_crop(
    parent: str, tag: str, end: str,
) -> None:
    """两处同名图片，第二处被改成隐藏或删去时，整稿来源和渲染记录都应拒绝。"""
    from docrestore.pipeline.pipeline import _preserves_document

    image = '<img src="images/0.png">'
    start = f"{parent}<{tag} hidden>{image}"
    sibling = f"<{tag}>"
    explicit = f"{start}</{tag}>{sibling}{image}</{tag}>{end}"
    source = f"{start}{sibling}{image}{end}"
    lost = f"{start}{sibling}{end}"
    hidden = f"{start}<{tag} hidden>{image}{end}"
    names = ["page"]
    for candidate, ok in ((explicit, True), (lost, False), (hidden, False)):
        assert preserves_crop_bindings(source, candidate, names) is ok
        assert preserves_tables_and_images(source, candidate) is ok
        for protected in (True, False):
            assert _preserves_document(
                source, candidate, names, protected=protected,
            ) is ok
            assert _preserves_document(
                source, candidate, None, protected=protected,
            ) is ok


def test_implicit_table_boundaries_keep_records_and_images() -> None:
    image = '<img src="images/0.png">'
    cell = f"<td><p>{image}"
    hidden = "<thead hidden><tr><th>甲"
    start = f"<table>{hidden}<tbody><tr><td>乙"
    source = f"{start}{cell}<tr><td>丙</table>"
    expanded = (
        f"<table>{hidden}</th></tr></thead><tbody><tr><td>乙</td>"
        f"{cell}</p></td></tr><tr><td>丙</td></tr></tbody></table>"
    )
    for before, after in ((source, expanded), (expanded, source)):
        assert preserves_tables_and_images(before, after)
        assert not preserves_tables_and_images(before, after.replace(image, ""))
        assert not preserves_tables_and_images(before, after.replace("丙", ""))


@pytest.mark.parametrize("suffix", ["", "&", "&#43", "&amp;"])
@pytest.mark.parametrize(("prefix", "gap", "end"), [
    ("- ", "\n- ", ""),
    ("> ", "\n\n", ""),
    ("[^n]: ", "\n\n", ""),
    ("|a|b|\n|---|---|\n|", "|", "|"),
    ("<div>", "\n\n$$\nx\n$$\n\n", "\n\n</div>"),
])
def test_markdown_parent_preserves_image_visibility(
    prefix: str, gap: str, end: str, suffix: str,
) -> None:
    image = '<img src="images/1.png">'
    start = prefix + "<p hidden>秘密" + suffix
    source = start + gap + image + end
    explicit = start + "</p>" + gap + image + end
    assert preserves_crop_bindings(source, explicit, ["a"])
    assert preserves_tables_and_images(source, explicit)
    assert not preserves_tables_and_images(source, source.replace(image, ""))
    assert not preserves_crop_bindings(
        source, source.replace("<img", "<img hidden"), ["a"],
    )


def test_footnote_retains_hidden_paragraph_until_its_last_child() -> None:
    image = '<img src="images/1.png">'
    start = "[^n]: <p hidden>秘密"
    note = f"{start}\n\n    {image}"
    source = f"{note}\n\n{image}"
    rows, _ = reading_markup(source)
    assert [im.visible for row in rows.values() for im in row] == [False, True]
    assert not preserves_tables_and_images(source, note)


@pytest.mark.parametrize(("style", "visible"), [
    ("opacity:0", False), ("opacity:0.0%", False), ("visibility:collapse", False),
    ("diSplay:/**/none", False), ("display:none;display:bad", False),
    ("display:none!important;display:block", False),
    ("display:none;display:block", True),
    ("display:none!important;display:block !important", True),
    ("display:block !important;display:none", True), ("opacity:0; opacity:0.1", True),
    ("--display:none", True), ("--x:visibility:hidden", True),
    ("--x:'a;display:none;'", True), ("/* display:none */", True),
    ("visibility:hidden;visibility:visible;opacity:0", False),
])
def test_style_declarations_apply_to_preservation_and_reading(
    style: str, visible: bool,
) -> None:
    source = '<img src="images/1.png">'
    proposed = f'<span style="{style}">{source}</span>'
    assert preserves_tables_and_images(source, proposed) is visible
    images, ranges = reading_markup(proposed)
    assert images[1][0].visible is visible
    assert ranges == ([] if visible else [(0, len(proposed.encode()))])


def test_images_and_tables_require_visible_contents_and_keep_nearby_text() -> None:
    table = "<table><tr><td>Item</td></tr></table>"
    image = '<img src="images/1.png">'
    source = f"Start\n\n{image}{table}\n\nEnd"
    assert preserves_tables_and_images(source, source.replace("Start", "**Start**"))
    for hidden in (
        source.replace(image, f"<template>{image}</template>"),
        source.replace("<img ", "<img hidden "),
        source.replace(table, f'<div style="display:none">{table}</div>'),
        source.replace("Item", "<span hidden>Item</span>"),
        source.replace(image + table, table + image),
        f"Start\n\nEnd\n\n{image}{table}",
    ):
        assert not preserves_tables_and_images(source, hidden)


def test_longer_repeated_section_retains_its_additional_field() -> None:
    source = "## Entry\n\nCommon\n\n## Entry\n\nCommon\n\nAdditional record"
    assert preserves_distinct_record_fields(source, source.replace("Common", "Shared"))
    assert not preserves_distinct_record_fields(
        source, source.replace("Additional record", "Common"),
    )
    assert preserves_distinct_record_fields(source, source.replace("## ", "### "))
    assert not preserves_distinct_record_fields("## One\n\nAlpha\n\n## Two\n\nBeta",
                                               "## One\n\nAlpha")


@pytest.mark.parametrize("title", ["", "## Readings\n\n"])
def test_unlabelled_records_in_one_section_cannot_disappear(title: str) -> None:
    source = title + "Station A\n\nStation B\n\nInstrument note."
    revised = source.replace("note", "annotation")
    assert preserves_distinct_record_fields(source, revised)
    for replacement in ("", "Station A\n\n", "<span hidden>Station B</span>\n\n"):
        assert not preserves_distinct_record_fields(
            source, source.replace("Station B\n\n", replacement),
        )
    assert not preserves_distinct_record_fields(
        source, title + "Station B\n\nStation A\n\nInstrument note.",
    )
