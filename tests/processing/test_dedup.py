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

"""PageDeduplicator 单元测试"""

from __future__ import annotations

from pathlib import Path

import pytest
from markdown_it import MarkdownIt

from docrestore.models import PageOCR, Region
from docrestore.output.markdown_refs import (
    _PARSER, PageImageLabels, image_references, image_spans, markdown_blocks,
    reading_markup,
)
from docrestore.output.renderer import (
    PageReferences, Renderer, published_images, strip_page_markers,
)
from docrestore.pipeline.config import DedupConfig
from docrestore.processing.cleaner import OCRCleaner
from docrestore.processing.dedup import (
    AdjacentSourceReview, IncrementalMerger, PageDeduplicator, retain_field_context,
)


def _make_dedup(
    threshold: float = 0.8,
    context_lines: int = 3,
    search_ratio: float = 0.3,
) -> PageDeduplicator:
    """创建 PageDeduplicator 实例"""
    return PageDeduplicator(
        DedupConfig(
            similarity_threshold=threshold,
            overlap_context_lines=context_lines,
            search_ratio=search_ratio,
        )
    )


@pytest.mark.parametrize(("markup", "caption"), [
    ("![图注][FIG]", "图注"), ("![fig][]", "fig"), ("![FIG]", "FIG"),
    ("[![图注][fig]][fig]", "图注"),
    ("> ![图注][fig]", "图注"),
    (r"![图\]注][fig]", r"图\]注"),
    ("| 图 | 代码 |\n|---|---|\n| ![图注][fig] | `![图注][fig]` |", "图注"),
])
def test_local_image_labels_keep_each_pages_crop_and_caption(
    markup: str, caption: str,
) -> None:
    """独立页可以复用引用标签，原文、快捷引用和实际文件都需保真。"""
    literal = "`![示例][fig]`"
    pages = [
        PageOCR(Path(name + ".png"), (1, 1), (
            f"{name} {literal}\n\n{markup}\n\n[原图][fig]\n\n"
            f'> [Fig]:\n> <images/0.jpg> "图题{name}"'
        )) for name in ("one", "two", "three")
    ]
    batch = _make_dedup().merge_all_pages(pages).markdown
    stream = IncrementalMerger(DedupConfig())
    for page in pages:
        stream.add_page(page)
    assert stream.get_markdown() == batch
    assert batch.count(literal) == len(pages)
    assert [(src, alt) for _, src, alt in image_references(batch)] == [
        (f"{name}_OCR/images/0.jpg", caption) for name in ("one", "two", "three")
    ]
    html = MarkdownIt("commonmark").enable("table").render(batch)
    for name in ("one", "two", "three"):
        assert f'<a href="{name}_OCR/images/0.jpg" title="图题{name}">原图</a>' in html


@pytest.mark.parametrize("label", ["图 例", "图　例", "图\u00a0例", "　", "\u00a0"])
@pytest.mark.parametrize("suffix", ["", "[]"])
def test_merged_crops_keep_their_bytes(tmp_path: Path, label: str, suffix: str) -> None:
    pages = []
    expected = []
    for name in ("one", "two"):
        crop = tmp_path / f"{name}_OCR/images/0.jpg"
        crop.parent.mkdir(parents=True)
        crop.write_bytes(name.encode())
        expected.append(crop.read_bytes())
        body = f"![{label}]{suffix}\n\n[{label}]: images/0.jpg"
        pages.append(PageOCR(Path(name + ".png"), (1, 1), body))
    batch = _make_dedup().merge_all_pages(pages).markdown
    stream = IncrementalMerger(DedupConfig())
    for page in pages:
        stream.add_page(page)
    assert stream.get_markdown() == batch
    rendered, _ = Renderer.resolve_images(batch, tmp_path)
    paths = [tmp_path / src for _, src, _ in image_references(rendered)]
    assert [path.read_bytes() for path in paths] == expected


@pytest.mark.parametrize("private", [None, False, True])
@pytest.mark.parametrize("label", [
    "图例", "images/0.png", "图 images/1.png 例", 'src="images/0.png"',
    r"a\](images/0.png)",
])
def test_path_in_a_label_does_not_take_a_crop_position(
    tmp_path: Path, label: str, private: bool | None,
) -> None:
    """标签消歧会在折叠引用处补全标签，不能干扰后面的跨页目标。"""
    entry = f"![{label}][]\n\n[{label}]: images/0.png"
    pages = []
    refs = PageReferences(private=private) if private is not None else None
    stream = IncrementalMerger(DedupConfig())
    for i, text in enumerate((entry, entry + "\n[x]: images/0.png", "![跨][x]")):
        directory = tmp_path / f"p{i}_OCR"
        (directory / "images").mkdir(parents=True)
        (directory / "images/0.png").write_bytes(bytes([i]))
        page = PageOCR(Path(f"p{i}.png"), (1, 1), text, output_dir=directory)
        pages.append(page)
        if refs is None:
            stream.add_page(page)
        else:
            marker, key = refs.register(page)
            stream.add_page(page, page_name=marker, ocr_dirname=key)
    merged = stream.get_markdown()
    if refs is None:
        assert merged == _make_dedup().merge_all_pages(pages).markdown
    result, _ = Renderer.resolve_images(merged, tmp_path, references=refs)
    images = list(image_references(result))
    assert [alt for _, _, alt in images] == [label, label, "跨"]
    assert [(tmp_path / path).read_bytes() for _, path, _ in images] == [
        bytes([i]) for i in (0, 1, 1)
    ]


@pytest.mark.parametrize(("label", "gap"), [
    ("图", " "), ("图", "\u3000"), ('src="images/0.png"', " "),
    (r"a\](images/0.png)", " "), ('src="images/0.png"', "\u00a0"),
])
def test_split_reference_uses_only_the_definition_target(
    tmp_path: Path, label: str, gap: str,
) -> None:
    pages = []
    stream = IncrementalMerger(DedupConfig())
    for i, body in enumerate((f"![甲][{label}]", f"[{label}]:{gap}images/1.png")):
        directory = tmp_path / f"p{i}_OCR"
        (directory / "images").mkdir(parents=True)
        for j in range(2):
            (directory / f"images/{j}.png").write_bytes(bytes((i, j)))
        page = PageOCR(Path(f"p{i}.png"), (1, 1), body, output_dir=directory)
        pages.append(page)
        stream.add_page(page)
    merged = stream.get_markdown()
    assert merged == _make_dedup().merge_all_pages(pages).markdown
    result, _ = Renderer.resolve_images(merged, tmp_path)
    assert result.count(label) == 2
    (_, path, alt), = image_references(result)
    assert alt == "甲"
    assert (tmp_path / path).read_bytes() == bytes((1, 1))


@pytest.mark.parametrize("reverse", [False, True])
def test_document_order_does_not_change_reference_parsing(reverse: bool) -> None:
    ordinary = "[ref]: images/a.png"
    options = dict(_PARSER.options)
    assert not options.get("inline_definitions")
    docs = [
        ("![x][图 例]\n\n[图\t例]: images/a.png", ["images/a.png"]),
        ("![x][图　例] ![y][图 例]\n\n[图 例]: images/a.png\n[图　例]: images/b.png",
         ["images/b.png", "images/a.png"]),
        ("![x][图\u00a0例]\n\n[图 例]: images/c.png", []),
    ]
    if reverse:
        docs.reverse()
    for doc, paths in [*docs, *reversed(docs)]:
        images, _ = reading_markup(doc)
        assert [im.path for im in images.get(1, [])] == paths
        assert [path for _, _, path in image_spans(doc)] == paths
        assert dict(_PARSER.options) == options
        assert not list(markdown_blocks(ordinary, {"definition"}))
        assert _PARSER.render(ordinary) == ""


def test_bom_is_only_consumed_at_the_start_of_each_bound_page() -> None:
    label = "图　例"
    paths = ["images/a.png", "images/b.png"]
    middle = "前\ufeff后"
    for order in (paths, paths[::-1]):
        labels = PageImageLabels()
        pages = [f"\ufeff[{label}]: {p}\r\n\r\n![{label}][]{middle}" for p in order]
        combined = "\r\n\r\n".join(labels.bind(page) for page in pages)
        assert combined.count(middle) == len(pages)
        assert combined.count("\ufeff") == len(pages)
        assert [path for _, _, path in image_spans(combined)] == order


def test_distinct_referenced_crops_cannot_prove_page_overlap() -> None:
    repeated = "图示\n![图][x]\n图注"
    definition = "[x]: images/0.jpg"
    first = PageOCR(Path("one.png"), (1, 1), f"{definition}\n\n{repeated}")
    second = PageOCR(Path("two.png"), (1, 1), f"{repeated}\n\n{definition}")
    dedup = _make_dedup()
    assert dedup.source_overlap(first, second) == 0
    merged = dedup.merge_all_pages([first, second]).markdown
    assert [src for _, src, _ in image_references(merged)] == [
        "one_OCR/images/0.jpg", "two_OCR/images/0.jpg",
    ]


@pytest.mark.parametrize("second_body", [
    "![外 ![内][a b]][a b]\n\n[a b]: images/0.jpg",
    "![外 [内][a b]][a b]\n\n[a b]: images/0.jpg",
    "> ![图][a\n> b]\n\n[a b]: images/0.jpg",
    "![a b][]\n\n> [a\n> b]: images/0.jpg",
    "![a b]\n\n[a b]: images/0.jpg\n[a b]: ignored.jpg",
])
def test_rewritten_page_keeps_rendering_and_source_lines_by_itself(
    second_body: str,
) -> None:
    """逐页渲染不得靠前页补齐嵌套图注，跨行标签不能挪动后续来源行。"""
    first = PageOCR(Path("one.png"), (1, 1), "![甲][a b]\n\n[a b]: images/0.jpg")
    second = PageOCR(Path("two.png"), (1, 1), second_body + "\n\n尾行")
    merged = _make_dedup().merge_all_pages([first, second]).markdown
    _, after = merged.split("<!-- page: two.png -->\n")
    expected = second.text.replace("images/", "two_OCR/images/")
    parser = MarkdownIt("commonmark")
    assert parser.render(after) == parser.render(expected)
    assert after.count("\n") == expected.count("\n")


def test_cross_page_image_reference_without_a_second_definition_is_preserved() -> None:
    first = PageOCR(Path("one.png"), (1, 1), "![甲][x]\n\n[x]: images/0.jpg")
    second = PageOCR(Path("two.png"), (1, 1), "另见 ![乙][x]")
    merged = _make_dedup().merge_all_pages([first, second]).markdown
    assert second.text in merged
    paths = [src for _, src, _ in image_references(merged)]
    assert paths == ["one_OCR/images/0.jpg"] * 2


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("private", [None, False, True])
def test_cross_page_definition_owns_only_used_crops(
    tmp_path: Path, reverse: bool, private: bool | None,
) -> None:
    """同名裁图只从定义页取，未用、仅作链接和示例的定义不能触发复制。"""
    unused = "[链接][普通]\n\n[普通]: images/1.jpg\n[闲置]: images/2.jpg"
    example = "`![示例][闲置]`"
    label = "图　例"
    bodies = {
        "a": f"![甲][{label}] [查看][{label}]\n\n{example}\n\n![本页](images/0.jpg)",
        "b": f'\ufeff> [{label}]:\r\n> <images/0.jpg> "题"\r\n\r\n{unused}',
    }
    pages: list[PageOCR] = []
    source, out = tmp_path / "source", tmp_path / "out"
    for name, body in bodies.items():
        root = source / f"{name}_cropped_OCR"
        (root / "images").mkdir(parents=True)
        for index in range(3):
            (root / f"images/{index}.jpg").write_bytes(f"{name}{index}".encode())
        pages.append(PageOCR(Path(name + ".jpg"), (1, 1), body, output_dir=root))
    if reverse:
        pages.reverse()
    refs = PageReferences(private=private) if private is not None else None
    stream = IncrementalMerger(DedupConfig())
    for page in pages:
        if refs is None:
            stream.add_page(page)
        else:
            before = stream.get_markdown()
            name, key = refs.register(page)
            stream.add_page(page, page_name=name, ocr_dirname=key)
            assert stream.get_markdown().startswith(before)
    merged = stream.get_markdown()
    if refs is None:
        assert merged == _make_dedup().merge_all_pages(pages).markdown
    if private and refs is not None:
        assert "_cropped" not in merged
        assert not any("]:" in merged[a:b] for a, b in refs.request_ranges(merged))
    result, _ = Renderer.resolve_images(
        merged, out, ocr_root_dir=source, references=refs,
    )
    paths = [src for _, src, _ in image_references(result)]
    assert len(paths) == 2
    assert sorted(f.read_bytes() for f in (out / "images").iterdir()) == [b"a0", b"b0"]
    assert [(out / src).read_bytes() for src in paths] == [b"b0", b"a0"]
    assert unused in result
    assert example in result
    assert f'<a href="{paths[0]}" title="题">' in _PARSER.render(result)
    if refs is not None:
        refs.finish(pages, out)
        assert published_images(out, out) == frozenset(paths)
        assert refs.missing_crop_counts() == []


@pytest.mark.parametrize("private", [False, True])
def test_cross_page_missing_crop_is_counted_on_the_definition_page(
    tmp_path: Path, private: bool,
) -> None:
    refs = PageReferences(private=private)
    stream = IncrementalMerger(DedupConfig())
    for name, text in (("a", "![甲][x]"), ("b", "[x]: images/7.jpg")):
        page = PageOCR(Path(f"{name}.png"), (1, 1), text, crop_sha256={})
        marker, key = refs.register(page)
        stream.add_page(page, page_name=marker, ocr_dirname=key)
    Renderer.resolve_images(stream.get_markdown(), tmp_path, references=refs)
    assert refs.missing_crop_counts() == [(2, 1)]
    assert not list((tmp_path / "images").iterdir())


@pytest.mark.parametrize("mode", ["batch", "stream", "registered", "private"])
@pytest.mark.parametrize(("bodies", "owner"), [
    (["![甲][x]\n\n~~~md", "[x]: images/0.jpg\n\n~~~", "[x]: images/0.jpg"], 2),
    (["![甲][x]\n\n~~~md", "[x]: images/0.jpg\n\n~~~", '[x]: images/0.jpg "题"'], 2),
    (["<!--", "[x]: images/0.jpg", "-->", "[x]: images/0.jpg", "![甲][x]"], 3),
    (["~~~", "[x]: images/0.jpg", "~~~", "[x]: images/0.jpg", "![甲][x]"], 3),
    (["开头\n\n重叠\n\n[x]: images/0.jpg",
      "重叠\n\n[x]: images/0.jpg\n\n结束", "![甲][x]"], 0),
    (["开头\n\n重叠\n\n[x]: images/0.jpg", "重叠\n\n[x]: images/0.jpg",
      "重叠\n\n[x]: images/0.jpg\n\n结束", "![甲][x]"], 0),
    (["[x]:\nimages/0.jpg\n\n末段", "images/0.jpg\n\n末段\n\n![甲][x]"], 0),
    (["[x]:\nimages/0.jpg\n\n末段",
      "images/0.jpg\n\n末段\n\n[y]: images/0.jpg\n\n![甲][x]"], 0),
    (["[x]:\r\nimages/0.jpg\r\n\r\n末段",
      "\ufeffimages/0.jpg\r\n\r\n末段\r\n\r\n[y]: images/0.jpg\r\n\r\n![甲][x]"], 0),
    (["![甲][x]\n\n示例 [y]:", "images/0.jpg\n\n[x]: images/0.jpg"], 1),
])
def test_definition_uses_retained_source_row(
    tmp_path: Path, mode: str, bodies: list[str], owner: int,
) -> None:
    """跨页围栏、注释和重叠都可能让登记首项或最近页标与有效定义的来源不一致。"""
    refs = (PageReferences(private=mode == "private")
            if mode in {"registered", "private"} else None)
    pages = []
    stream = IncrementalMerger(DedupConfig())
    source, out = tmp_path / "source", tmp_path / "delivery"
    for index, body in enumerate(bodies):
        directory = source / f"p{index}_OCR"
        crop = directory / "images/0.jpg"
        crop.parent.mkdir(parents=True)
        crop.write_bytes(bytes([index]))
        page = PageOCR(Path(f"p{index}.png"), (1, 1), body, output_dir=directory)
        pages.append(page)
        if refs:
            name, key = refs.register(page)
            stream.add_page(page, page_name=name, ocr_dirname=key)
        else:
            stream.add_page(page)
    merged = (_make_dedup().merge_all_pages(pages).markdown
              if mode == "batch" else stream.get_markdown())
    names = set(refs.source_names) if refs else {p.image_path.name for p in pages}
    preview, _ = Renderer.resolve_images(
        merged, out, ocr_root_dir=source, references=refs,
    )
    body = strip_page_markers(preview, names)
    (_, path, _), = image_references(body)
    assert (out / path).read_bytes() == bytes([owner])
    assert list((out / "images").iterdir()) == [out / path]
    if owner and len(bodies) > 2:
        assert bodies[1] in body
    if len(bodies) == 2 and owner:
        assert "示例 [y]:\n\nimages/0.jpg" in body


@pytest.mark.parametrize("private", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("gap", [2, 3, 4, 5])
def test_cleaned_definition_keeps_its_source(
    tmp_path: Path, private: bool, reverse: bool, gap: int,
) -> None:
    """页内空行会改变行号，示例与定义的相对目标仍各自属于原页。"""
    pages = [
        ("a", "![图][x]" + "\n" * gap + "示例 [x]: images/0.png"),
        ("b", "[x]: images/0.png"),
    ]
    if reverse:
        pages.reverse()
    refs = PageReferences(private=private)
    stream = IncrementalMerger(DedupConfig())
    for name, body in pages:
        folder = tmp_path / f"{name}_OCR"
        (folder / "images").mkdir(parents=True)
        (folder / "images/0.png").write_bytes(name.encode())
        page = PageOCR(Path(name + ".png"), (1, 1), body, output_dir=folder)
        marker, key = refs.register(page)
        stream.add_page(page, page_name=marker, ocr_dirname=key)
    merged = OCRCleaner().clean_text(stream.get_markdown())
    result, _ = Renderer.resolve_images(merged, tmp_path, references=refs)
    (_, path, _), = image_references(strip_page_markers(result, set(refs.source_names)))
    assert (tmp_path / path).read_bytes() == b"b"
    assert "示例 [x]: images/0.png" in result
    assert list((tmp_path / "images").iterdir()) == [tmp_path / path]


def test_image_identity_compares_each_use_in_reading_order() -> None:
    """定义顺序与目标均不变，改换引用处的顺序仍会串图。"""
    from docrestore.output.markdown_refs import preserves_crop_bindings

    raw = (
        "<!-- page: a -->\n![甲][x] ![乙][y] ![丙][x]\n\n"
        "<!-- page: b -->\n[x]: images/0.jpg\n\n"
        "<!-- page: c -->\n[y]: images/0.jpg"
    )
    names = {"a", "b", "c"}
    assert preserves_crop_bindings(raw, raw.replace("甲", "图甲"), names)
    assert not preserves_crop_bindings(raw, raw.replace("丙][x]", "丙][y]"), names)
    assert not preserves_crop_bindings(
        raw, raw.replace("甲][x] ![乙][y]", "甲][y] ![乙][x]"), names,
    )


@pytest.mark.parametrize("container", [
    "前😀 {} 尾", "> 前😀 {} 尾", "- [x] 前😀 {} 尾",
    "| 甲 | 乙 |\r\n|---|---|\r\n| `![图][x]` | 前😀 \\| {} |",
    "[^n]: 前😀\r\n\r\n    续段 {}\r\n\r\n参见 [^n]",
])
@pytest.mark.parametrize(("first", "second"), [
    ("![图][x]", "![图][y]"),
    ("![图][x]", "![图][x]"),
    ("![图](images/0.png)", "![图](images/0.png)"),
    ('<img src="b_OCR/images/0.png">', "<img src=c_OCR/images/0.png>"),
])
def test_image_identity_includes_visibility_at_each_use(
    container: str, first: str, second: str,
) -> None:
    """同名裁图顺序与可见路径均不变，也不能把一处的可见性移到另一处。"""
    from docrestore.output.markdown_refs import preserves_crop_bindings

    names = {"a", "b", "c"}
    template = (
        "<!-- page: a -->\r\n\ufeff" + container
        + "\r\n\r\n<!-- page: b -->\r\n[x]: images/0.png"
        + "\r\n\r\n<!-- page: c -->\r\n[y]: images/0.png"
    )
    original = template.format(f"{first} <span hidden>{second}</span>")
    moved = template.format(f"<span hidden>{first}</span> {second}")
    equivalent = original.replace("span hidden", 'span style="display: none"')
    assert preserves_crop_bindings(original, equivalent, names)
    assert not preserves_crop_bindings(original, moved, names)


def test_image_identity_across_hidden_blocks_and_literal_tags() -> None:
    from docrestore.output.markdown_refs import preserves_crop_bindings

    source = (
        "<!-- page: a -->\n`<span hidden>` ![甲][x]\n\n"
        "<span hidden>\n\n![乙][y]\n\n</span>\n\n"
        "<!-- page: b -->\n[x]: images/0.png\n\n"
        "<!-- page: c -->\n[y]: images/0.png"
    )
    names = {"a", "b", "c"}
    literal = source.replace("`<span hidden>`", "示例")
    shown = source.replace("\n<span hidden>", "\n<span>")
    assert preserves_crop_bindings(source, literal, names)
    assert not preserves_crop_bindings(source, shown, names)


@pytest.mark.parametrize("before", [False, True])
def test_delivery_number_does_not_register_a_new_private_request(
    tmp_path: Path, before: bool,
) -> None:
    """交付时才使用的编号不在请求材料中，模型补出的同形引用仍然无效。"""
    refs = PageReferences(private=True)
    use, definition = "![甲][x]", "[x]: images/7.jpg"
    first, _ = refs.register(PageOCR(Path("one.png"), (1, 1), use))
    second, key = refs.register(PageOCR(Path("two.png"), (1, 1), definition))
    crop = tmp_path / "two_OCR/images/7.jpg"
    crop.parent.mkdir(parents=True)
    crop.write_bytes(b"source")
    guessed = f"![乙]({key}/images/0.jpg)"
    lines = [f"<!-- page: {first} -->\n{use}", f"<!-- page: {second} -->\n{definition}"]
    lines.insert(0 if before else len(lines), guessed)
    body = "\n\n".join(lines)
    assert refs.request_ranges(guessed) == ()
    result, protected = Renderer.resolve_images(body, tmp_path, references=refs)
    assert refs.request_ranges(guessed) == ()
    assert len(protected) == 1
    assert "![乙]()" in result
    (_, src, _), = image_references(result)
    assert (tmp_path / src).read_bytes() == crop.read_bytes()


def test_missing_source_row_cannot_borrow_a_crop_from_code(tmp_path: Path) -> None:
    refs = PageReferences(private=True)
    definition = "[x]: images/0.jpg"
    source = ["![图][x]\n\n~~~md", definition, "~~~\n\n正文"]
    stream = IncrementalMerger(DedupConfig())
    for i, text in enumerate(source):
        page = PageOCR(Path(f"{i}.jpg"), (1, 1), text)
        name, key = refs.register(page)
        stream.add_page(page, page_name=name, ocr_dirname=key)
    changed = stream.get_markdown() + "\n\n" + definition
    with pytest.raises(ValueError, match="来源行"):
        Renderer.resolve_images(changed, tmp_path, references=refs)
    assert not list((tmp_path / "images").iterdir())


def test_retained_field_context_is_bounded_and_drops_other_text() -> None:
    """隐私归并只暂存有限字段行，不保留普通段落。"""
    context = retain_field_context([], "姓名: 合成值\n普通段落", separate_next=True)
    assert context == ["姓名: 合成值", "", ""]
    context = retain_field_context(context, "后续正文\n" * 32, separate_next=False)
    assert len(context) == 32
    assert set(context) == {""}


def test_inexact_overlap_is_reported_without_changing_the_merge() -> None:
    """空行差异不能静默漏报，也不能仅因相似而删除任一来源。"""
    shared = ["alpha operation", "beta operation", "gamma operation", "delta operation"]
    first = "\n".join(["first unique", *shared])
    following = "\n".join([shared[0], "", *shared[1:], "second unique"])
    dedup = _make_dedup()
    candidate = dedup.find_overlap_review_candidate(first, following)
    assert candidate is not None
    assert candidate.matched_lines == 4
    assert (candidate.previous_start_line, candidate.previous_end_line) == (2, 5)
    assert (candidate.following_start_line, candidate.following_end_line) == (1, 5)
    merged = dedup.merge_two_pages(first, following)
    assert merged.overlap_lines == 0
    assert first in merged.text
    assert following in merged.text


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\x85"])
def test_inline_separator_is_one_record_across_mergers(separator: str) -> None:
    shared = "附注\n样本" + separator + "末行"
    first = PageOCR(Path("first.jpg"), (1, 1), "标题\n" + shared)
    second = PageOCR(Path("second.jpg"), (1, 1), shared + "\n收尾")
    dedup = _make_dedup()
    batch = dedup.merge_all_pages([first, second]).markdown
    stream = IncrementalMerger(DedupConfig())
    stream.add_page(first)
    stream.add_page(second)
    assert stream.get_markdown() == batch
    assert batch.count(shared) == 1
    assert dedup.source_overlap(first, second) == 2
    candidate = dedup.find_exact_overlap_review_candidate(first.text, second.text)
    assert candidate is not None
    assert candidate.previous_start_line == 2
    assert candidate.previous_end_line == 3
    assert candidate.following_end_line == 2
    assert candidate.matched_lines == 2


def test_exact_overlap_does_not_need_an_inexact_review_candidate() -> None:
    shared = ["alpha operation", "beta operation", "gamma operation"]
    first = "\n".join(["first unique", *shared])
    following = "\n".join([*shared, "second unique"])
    assert _make_dedup().find_overlap_review_candidate(first, following) is None


def test_overlap_review_only_compares_adjacent_sources() -> None:
    review = AdjacentSourceReview(_make_dedup())
    shared = ["alpha operation", "beta operation", "gamma operation", "delta operation"]
    first = "\n".join(["first unique", *shared])
    following = "\n".join([shared[0], "", *shared[1:], "third unique"])
    assert review.advance(first) is None
    assert review.advance("entirely unrelated intermediate page") is None
    assert review.advance(following) is None


class TestMergeTwoPages:
    """merge_two_pages 测试"""

    def test_overlap_detected(self) -> None:
        """有明确重叠时，重叠只保留一份"""
        text_a = "行1\n行2\n行3\n行4\n行5\n重叠行A\n重叠行B\n重叠行C"
        text_b = "重叠行A\n重叠行B\n重叠行C\n行6\n行7\n行8"
        dedup = _make_dedup(threshold=0.5, search_ratio=0.5)
        result = dedup.merge_two_pages(text_a, text_b)
        assert result.overlap_lines > 0
        assert result.similarity > 0.5
        # 重叠内容只出现一次
        assert result.text.count("重叠行A") == 1
        # 非重叠内容都在
        assert "行1" in result.text
        assert "行8" in result.text

    def test_no_overlap(self) -> None:
        """无重叠时直接拼接"""
        text_a = "完全不同的内容A"
        text_b = "完全不同的内容B"
        dedup = _make_dedup(search_ratio=1.0)
        result = dedup.merge_two_pages(text_a, text_b)
        assert result.overlap_lines == 0
        assert "完全不同的内容A" in result.text
        assert "完全不同的内容B" in result.text

    def test_adjacent_source_overlap_requires_a_matching_published_tail(self) -> None:
        """来源显示重叠，但累计成稿尾部已变化时不得裁掉新页。"""
        previous = "前页独有\n共同甲\n共同乙"
        published = "前页独有\n共同甲\n被改写的尾行"
        following = "共同甲\n共同乙\n后页独有"
        result = _make_dedup().merge_two_pages(
            published, following, previous_source=previous,
        )
        assert result.overlap_lines == 0
        assert published in result.text
        assert following in result.text

    def test_empty_text(self) -> None:
        """空文本处理"""
        dedup = _make_dedup()
        result = dedup.merge_two_pages("", "内容B")
        assert "内容B" in result.text
        assert result.overlap_lines == 0

    def test_long_overlap_with_repeated_lines_uses_the_full_match(self) -> None:
        """超过 20 行且局部重复时，不能只裁掉较短的偶然前后缀。"""
        repeated = "重复的采样说明"
        anchor = "本轮校验的唯一记录"
        overlap = [repeated] * 12 + [anchor] + [repeated] * 17
        first = "\n".join(["上一页独有", *overlap])
        second = "\n".join([*overlap, "下一页独有"])
        result = _make_dedup().merge_two_pages(first, second)
        assert result.overlap_lines == len(overlap)
        assert result.text.splitlines() == ["上一页独有", *overlap, "下一页独有"]

    def test_repeated_one_line_cannot_prove_independent_records_overlap(self) -> None:
        """公共模板只有一类重复行时，不删后页的独立记录。"""
        repeated = "共同模板行"
        first = "\n".join(["编号：A", *([repeated] * 25)])
        second = "\n".join([*([repeated] * 25), "编号：B"])
        result = _make_dedup().merge_two_pages(first, second)
        assert result.overlap_lines == 0
        assert result.text.count(repeated) == 50
        assert "编号：A" in result.text
        assert "编号：B" in result.text

    @pytest.mark.parametrize("field", ["姓名", "联系方式", "record id"])
    def test_conflicting_neighbor_fields_block_apparent_long_overlap(
        self, field: str,
    ) -> None:
        """公共模板前后的关键字段不同，不能删掉后面记录的相同部分。"""
        shared = [f"共同说明 {number}" for number in range(30)]
        first = "\n".join([f"{field}: 值甲", *shared])
        second = "\n".join([*shared, f"{field}: 值乙"])
        result = _make_dedup().merge_two_pages(first, second)
        assert result.overlap_lines == 0
        assert result.text.count(shared[0]) == 2
        assert result.text.count(shared[-1]) == 2
        assert f"{field}: 值甲" in result.text
        assert f"{field}: 值乙" in result.text

    def test_matching_neighbor_fields_allow_verified_overlap(self) -> None:
        shared = ["明确的首行", "明确的续行"]
        first = "\n".join(["姓名: 合成值", *shared])
        second = "\n".join([*shared, "姓名: 合成值"])
        result = _make_dedup().merge_two_pages(first, second)
        assert result.overlap_lines == len(shared)
        assert result.text.count(shared[0]) == 1
        assert result.text.count("姓名: 合成值") == 2

    @pytest.mark.parametrize(
        ("first_line", "second_line"),
        [
            ('message = "one  two"', 'message = "one two"'),
            ("  execute()", "    execute()"),
        ],
    )
    def test_code_whitespace_difference_is_not_overlap(
        self, first_line: str, second_line: str,
    ) -> None:
        """字符串中的空格与代码缩进可能改变含义，不能作为同一来源。"""
        first = f"上页独有\n{first_line}\nreturn result"
        second = f"{second_line}\nreturn result\n下页独有"
        result = _make_dedup().merge_two_pages(first, second)
        assert result.overlap_lines == 0
        assert first_line in result.text
        assert second_line in result.text

    def test_short_tail_head_overlap(self) -> None:
        """短跨页重叠（2-3 行）必须被检测到。

        回归：DDR_适配指南 案例——上页末尾 "也可以在..." + "Usage: ..."
        与下页开头完全一致，旧版 find_longest_match 被 A 中间巧合的
        "Plain Text 复制代码" + 空行重复骗走，导致这 2 行重复保留。
        新版 suffix-prefix 锚定应该精确去重。
        """
        text_a = (
            "前面内容\n\n"
            "Plain Text 复制代码\n\n"  # A 中间的巧合重复
            "一些代码\n\n"
            "Plain Text 复制代码\n\n"  # A 中间再次出现
            "更多代码\n\n"
            "也可以在 Uboot 命令行，通过 stress_test 压测 DDR 读写的正确性\n\n"
            "Usage: stress_test [start end [pattern [iterations]]]"
        )
        text_b = (
            "也可以在 Uboot 命令行，通过 stress_test 压测 DDR 读写的正确性\n\n"
            "Usage: stress_test [start end [pattern [iterations]]]\n\n"
            "Plain Text 复制代码\n\n"
            "1 实际压测代码"
        )
        dedup = _make_dedup(threshold=0.8, search_ratio=0.7)
        result = dedup.merge_two_pages(text_a, text_b)
        # 真正的跨页重叠应被识别
        assert result.overlap_lines > 0
        # 两行跨页重复仅保留一次
        assert result.text.count("也可以在 Uboot 命令行") == 1
        assert result.text.count(
            "Usage: stress_test [start end [pattern [iterations]]]"
        ) == 1
        # B 的新内容完整保留
        assert "1 实际压测代码" in result.text

    def test_middle_coincidence_not_merged(self) -> None:
        """A 中间与 B 头部的巧合重复不应被误判为页面重叠。

        A 的 *尾部* 不包含 B 的头部，但 A 中间恰好有几行与 B 开头相同。
        旧版 find_longest_match 会锁定这个中间匹配导致错误去重 B 的开头。
        新版锚定约束应拒绝这种匹配。
        """
        text_a = (
            "第一段内容\n"
            "巧合行X\n"
            "巧合行Y\n"
            "中间别的内容\n"
            "A 尾部独有的内容\n"
            "A 最后一行"
        )
        text_b = (
            "巧合行X\n"
            "巧合行Y\n"
            "B 独有的新内容\n"
            "B 最后一行"
        )
        dedup = _make_dedup(threshold=0.5, search_ratio=1.0)
        result = dedup.merge_two_pages(text_a, text_b)
        # 不应识别为重叠
        assert result.overlap_lines == 0
        # A、B 完整保留
        assert "A 尾部独有的内容" in result.text
        assert "B 独有的新内容" in result.text
        # 巧合行 A 里一次、B 里一次，合计两次
        assert result.text.count("巧合行X") == 2


class TestMergeAllPages:
    """merge_all_pages 测试"""

    def test_page_markers_inserted(self) -> None:
        """每页头部插入页边界标记"""
        pages = [
            PageOCR(
                image_path=Path("/img/page1.jpg"),
                image_size=(100, 100),
                raw_text="",
                cleaned_text="第一页内容",
            ),
            PageOCR(
                image_path=Path("/img/page2.jpg"),
                image_size=(100, 100),
                raw_text="",
                cleaned_text="第二页内容",
            ),
        ]
        dedup = _make_dedup()
        doc = dedup.merge_all_pages(pages)
        assert "<!-- page: page1.jpg -->" in doc.markdown
        assert "<!-- page: page2.jpg -->" in doc.markdown

    def test_image_reference_rewrite(self) -> None:
        """图片引用重写为 {stem}_OCR/images/N.jpg"""
        pages = [
            PageOCR(
                image_path=Path("/img/page1.jpg"),
                image_size=(100, 100),
                raw_text="",
                cleaned_text="文本\n![](images/0.jpg)\n更多文本",
            ),
        ]
        dedup = _make_dedup()
        doc = dedup.merge_all_pages(pages)
        assert "![](page1_OCR/images/0.jpg)" in doc.markdown
        assert "![](images/0.jpg)" not in doc.markdown

    def test_regions_collected(self) -> None:
        """所有页的 regions 汇总到 images"""
        r1 = Region(bbox=(0, 0, 10, 10), label="img1")
        r2 = Region(bbox=(20, 20, 30, 30), label="img2")
        pages = [
            PageOCR(
                image_path=Path("/img/page1.jpg"),
                image_size=(100, 100),
                raw_text="",
                cleaned_text="页1",
                regions=[r1],
            ),
            PageOCR(
                image_path=Path("/img/page2.jpg"),
                image_size=(100, 100),
                raw_text="",
                cleaned_text="页2",
                regions=[r2],
            ),
        ]
        dedup = _make_dedup()
        doc = dedup.merge_all_pages(pages)
        assert len(doc.images) == 2

    def test_progress_callback(self) -> None:
        """进度回调被调用"""
        pages = [
            PageOCR(
                image_path=Path(f"/img/page{i}.jpg"),
                image_size=(100, 100),
                raw_text="",
                cleaned_text=f"页{i}内容各不相同第{i}段",
            )
            for i in range(3)
        ]
        dedup = _make_dedup()
        progress_calls: list[tuple[int, int]] = []
        dedup.merge_all_pages(
            pages,
            on_progress=lambda c, t: progress_calls.append(
                (c, t)
            ),
        )
        assert len(progress_calls) == 2
        assert progress_calls[0][0] == 1
        assert progress_calls[1][0] == 2

    def test_empty_pages(self) -> None:
        """空页面列表返回空文档"""
        dedup = _make_dedup()
        doc = dedup.merge_all_pages([])
        assert doc.markdown == ""
        assert doc.images == []

    def test_single_page(self) -> None:
        """单页不做合并"""
        pages = [
            PageOCR(
                image_path=Path("/img/page1.jpg"),
                image_size=(100, 100),
                raw_text="",
                cleaned_text="唯一一页",
            ),
        ]
        dedup = _make_dedup()
        doc = dedup.merge_all_pages(pages)
        assert "唯一一页" in doc.markdown
        assert "<!-- page: page1.jpg -->" in doc.markdown

    def test_page_marker_order_preserved(self) -> None:
        """多页合并后 page marker 顺序与输入一致"""
        pages = [
            PageOCR(
                image_path=Path(f"/img/page{i}.jpg"),
                image_size=(100, 100),
                raw_text="",
                cleaned_text=f"独立内容第{i}段不会重复ABC{i}XYZ",
            )
            for i in range(5)
        ]
        dedup = _make_dedup()
        doc = dedup.merge_all_pages(pages)

        # 提取所有 page marker 的文件名
        import re
        markers = re.findall(
            r"<!-- page: (page\d+\.jpg) -->", doc.markdown,
        )
        expected = [f"page{i}.jpg" for i in range(5)]
        assert markers == expected

    def test_false_overlap_does_not_reorder_markers(
        self,
    ) -> None:
        """相似内容误判重叠时，page marker 仍保持正确顺序"""
        # 模拟 OCR 退化：多页产生相似垃圾文本
        pages = [
            PageOCR(
                image_path=Path(f"/img/page{i}.jpg"),
                image_size=(100, 100),
                raw_text="",
                cleaned_text=(
                    f"性能优化 性能优化 性能优化\n"
                    f"TH1520 诊断手册\n"
                    f"独立内容行{i}"
                ),
            )
            for i in range(4)
        ]
        dedup = _make_dedup(search_ratio=0.7)
        doc = dedup.merge_all_pages(pages)

        import re
        markers = re.findall(
            r"<!-- page: (page\d+\.jpg) -->", doc.markdown,
        )
        expected = [f"page{i}.jpg" for i in range(4)]
        assert markers == expected
