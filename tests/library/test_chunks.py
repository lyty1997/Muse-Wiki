# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""#206 合成输入经真实暂存、准入与固定版本回读，逐字节核对 C1 清单。"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from docrestore.library.chunks import (
    LIMIT, TARGET, Manifest, Provenance, Root, build_manifest, totals,
)
from docrestore.library import reading, removals
from docrestore.library.contracts import LibraryError, Principal, digest, new_id
from docrestore.library.schema import connect
from docrestore.library.store import Store
from docrestore.library.tables import AmbiguousTable
from docrestore.models import PageOCR
from docrestore.output.markdown_refs import placed_images
from docrestore.output.renderer import Renderer
from docrestore.pipeline.config import DedupConfig
from docrestore.processing.dedup import IncrementalMerger, PageDeduplicator
from scripts.wiki_c0 import figure, source

from .admit_support import Json, admit, read, url
from .code_support import code_task
from .stage_support import pasted, prepare
from .task_support import fixture_task


def build(
    store: Store, owner: Principal, saved: Json, origin: Provenance | None = None,
) -> Manifest:
    return build_manifest(
        store, owner, saved["source_id"], saved["revision_id"], provenance=origin,
    )


async def verify(desk: AsyncClient, saved: Json, result: Manifest) -> None:
    """普通记录的清单、证据根和阅读块必须属于同一份回执。"""
    page = await read(desk, saved)
    assert result.source == page["source_id"] == saved["source_id"]
    assert result.revision == page["revision_id"] == saved["revision_id"]
    assert result.kind == "record"
    root = Root(source=saved["source_id"], evidence=saved["revision_id"])
    assert result.roots == {root}
    blocks = {b["block_id"]: b for b in page["blocks"]}
    for ordinal, chunk in enumerate(result.chunks):
        assert chunk.ordinal == ordinal
        assert 0 < len(chunk.text) <= LIMIT
        for part in (*chunk.context, *chunk.parts):
            block = blocks[part.block]
            assert chunk.unit == block["unit_id"]
            begin = block["span"]["start"]
            assert begin <= part.start <= part.end <= block["span"]["end"]
            assert block["text"].encode()[
                part.start - begin:part.end - begin
            ] == part.text.encode()


async def test_revision_and_provenance(
    desk: AsyncClient, store: Store, owner: Principal,
) -> None:
    item = await prepare(desk, pasted(new_id()))
    with pytest.raises(LibraryError, match="LIBRARY_NOT_FOUND"):
        build_manifest(store, owner, item["stage_id"], item["snapshot"])
    saved = await admit(desk, store, item)
    record = build(store, owner, saved)
    with pytest.raises(LibraryError, match="LIBRARY_NOT_FOUND"):
        build(store, replace(owner, purpose="read_only"), saved)
    for kind in ("draft", "suggestion", "inference"):
        withheld = build(store, owner, saved, Provenance.model_validate({"kind": kind}))
        assert not withheld.count
        assert not withheld.roots
        assert withheld.excluded
    opinion = await admit(desk, store, await prepare(desk, pasted(new_id())))
    voice = build(store, owner, opinion, Provenance(kind="opinion"))
    assert voice.kind == "opinion"
    assert totals([voice]) == (1, 0)
    root = Root(source=record.source, evidence=record.revision)
    derived = Provenance(kind="inference", roots=(root, root))
    summaries = [
        build(store, owner, await admit(
            desk, store, await prepare(desk, pasted(new_id())),
        ), derived) for _ in range(2)
    ]
    assert totals([record, *summaries, record, voice]) == (4, 1)
    with pytest.raises(ValueError, match="不一致"):
        totals([record, replace(record, version="other")])
    changed = await admit(desk, store, await prepare(desk, pasted(new_id())), saved)
    with pytest.raises(LibraryError, match="LIBRARY_NOT_FOUND"):
        build(store, owner, saved)
    response = await desk.delete(
        "sources/" + changed["source_id"],
        params={"expected_revision_id": changed["revision_id"]},
        headers={"Idempotency-Key": new_id()},
    )
    assert response.status_code == 200
    with pytest.raises(LibraryError, match="LIBRARY_NOT_FOUND"):
        build(store, owner, changed)


async def test_chapter_offsets_and_graphemes(
    desk: AsyncClient, store: Store, owner: Principal,
) -> None:
    phrase = "一" * 300 + "。"
    grapheme = "👩🏽‍💻e\u0301"
    body = "# 同名\n\n短段\n\n短段\n\n# 同名\n\n" + phrase + grapheme * 250
    saved = await admit(desk, store, await prepare(desk, pasted(body)))
    result = build(store, owner, saved)
    assert build(store, owner, saved) == result
    await verify(desk, saved, result)
    first, pair, second, sentence, *rest = result.chunks
    assert first.text == second.text
    assert pair.parts[0].text == pair.parts[1].text
    assert pair.parts[0].start != pair.parts[1].start
    assert pair.headings != sentence.headings
    assert sentence.text == phrase
    assert "".join(part.text for part in rest) == grapheme * 250
    for part in rest:
        assert not part.text.startswith(("\u0301", "🏽", "\u200d", "💻"))


@pytest.mark.parametrize("atom", [
    "$" + "x" * LIMIT + "$", "$$\n" + "x" * LIMIT + "\n$$",
    "a" + "\u0301" * LIMIT, " " * 4 + "a" * LIMIT,
])
async def test_oversized(
    desk: AsyncClient, store: Store, owner: Principal, atom: str,
) -> None:
    body = "首段\n\n" + atom + "\n\n末段"
    saved = await admit(desk, store, await prepare(desk, pasted(body)))
    result = build(store, owner, saved)
    await verify(desk, saved, result)
    gap, = result.excluded
    assert gap.reason == "OVERSIZED"
    assert body.encode()[gap.start:gap.end].decode() == atom
    assert [c.text for c in result.chunks] == [body[:2], body[-2:]]


@pytest.mark.parametrize("html", [False, True])
async def test_tables(
    desk: AsyncClient, store: Store, owner: Principal, html: bool,
) -> None:
    rows = ["a" * (TARGET + 8) + str(n) for n in range(4)]
    header = "重量 (kg)"
    if html:
        table = f"<table><tr><th>{header}</th></tr>" + "".join(
            f"<tr><td>{r}</td></tr>" for r in rows
        ) + "</table>"
    else:
        table = f"|{header}|\n|---|\n" + "\n".join(f"|{r}|" for r in rows)
    saved = await admit(desk, store, await prepare(desk, pasted(table)))
    result = build(store, owner, saved)
    await verify(desk, saved, result)
    assert result.count == len(rows)
    assert [c.parts[-1].text for c in result.chunks] == rows
    first, *later = result.chunks
    assert first.parts[0].text == header
    assert all(c.context == (first.parts[0],) for c in later)
    assert sum(p.text == header for c in result.chunks for p in c.parts) == 1


@pytest.mark.parametrize("prefix", ["\ufeff", "[^中文]: ", "\ufeff<div>一</div>\n\n"])
@pytest.mark.parametrize("legacy", [False, True])
async def test_physical_literal_long_table(
    desk: AsyncClient, store: Store, owner: Principal, monkeypatch: pytest.MonkeyPatch,
    prefix: str, *, legacy: bool,
) -> None:
    rows = ["数" * 520, "值" * 520]
    raw = (
        prefix + "<table><tr><td>甲😀\n\n`</td>` 112.8\n\n<td hidden>秘密<td>乙"
        + "".join(f"<tr><td>{value}<td>x<td>y" for value in rows) + "</table>"
    )
    with monkeypatch.context() as patch:
        if legacy:
            patch.setattr(reading, "html_table", _unaligned)
        stage = await prepare(desk, pasted(raw))
        saved = await admit(desk, store, stage)
    before = (await read(desk, saved))["blocks"]
    cells = [a for b in before for a in b["anchors"] if a["kind"] == "cell"]
    assert len(cells) == (0 if legacy else 9)
    manifest = build(store, owner, saved)
    await verify(desk, saved, manifest)
    text = "\n".join(c.text for c in manifest.chunks)
    assert text.count("112.8") == 1
    assert "秘密" not in text
    assert all(text.count(row) == 1 for row in rows)
    assert (await read(desk, saved))["blocks"] == before


@pytest.mark.parametrize("literal", [
    "`</td>`", r"\</td>", "`<td>`", "`</table>`", "~~~\n</tr>\n~~~",
])
@pytest.mark.parametrize("prefix", ["", "> "])
async def test_physical_literal_slices(
    desk: AsyncClient, store: Store, owner: Principal, literal: str, prefix: str,
) -> None:
    """独立核对原始格值的结尾，避免完整阅读正常、C1 却丢掉后半格。"""
    number = "112.8"
    for end in ("", "</td>"):
        raw = f"<table><tr><td>甲😀\n\n{literal}\n{number}\n\n{end}<td>乙</table>"
        body = "\r\n".join(prefix + line for line in raw.splitlines())
        stage = await prepare(desk, pasted(body))
        saved = await admit(desk, store, stage)
        page = await read(desk, saved)
        block, = page["blocks"]
        cells = block["table"]["cells"]
        assert len(cells) == 2
        stop = cells[0]["value"]["end"]
        unit, = stage["units"]
        assert unit["text"].encode()[stop:].startswith((end + "<td>").encode())
        result = build(store, owner, saved)
        await verify(desk, saved, result)
        assert not result.excluded
        assert "".join(c.text for c in result.chunks).count(number) == 1


@pytest.mark.parametrize(("implicit", "legacy"), [
    (True, False), (True, True), (False, False),
])
async def test_implicit_table_rows_across_snapshots(
    desk: AsyncClient, store: Store, owner: Principal, monkeypatch: pytest.MonkeyPatch,
    implicit: bool, legacy: bool,
) -> None:
    """旧版的整表块保留原身份，重建时同样能按行对账。"""
    header, caption, secret = "重量 (kg)", "表题😀", new_id()
    rows = ["数" * (TARGET + 8) + str(i) for i in range(4)]
    body = (
        f"<table><caption>{caption}</caption><thead><tr><th>{header}</th></tr>"
        "</thead><tbody>" + "".join(
            f"<tr><td><span hidden>{secret}</span>{r}</td></tr>" for r in rows
        ) + "</tbody></table>"
    )
    if implicit:
        for tag in ("th", "td", "tr", "thead", "tbody"):
            body = body.replace(f"</{tag}>", "")
    with monkeypatch.context() as patch:
        if legacy:
            patch.setattr(reading, "html_table", _unaligned)
        saved = await admit(desk, store, await prepare(desk, pasted(body)))
    block, = (await read(desk, saved))["blocks"]
    assert block["reason"] == ("TABLE_UNALIGNED" if legacy else None)
    assert sum(a["kind"] == "cell" for a in block["anchors"]) == (
        0 if legacy else 1 + len(rows)
    )
    manifest = build(store, owner, saved)
    await verify(desk, saved, manifest)
    assert not manifest.excluded
    title, first, *rest = manifest.chunks
    assert title.text == caption
    assert first.parts[0].text == header
    assert [c.parts[-1].text for c in (first, *rest)] == rows
    assert all(c.context == (first.parts[0],) for c in rest)
    assert all(secret not in c.text for c in manifest.chunks)
    assert (await read(desk, saved))["blocks"] == [block]


def _unaligned(*_: object) -> None:
    raise AmbiguousTable


@pytest.mark.parametrize("quote", ["> ", "> > "])
@pytest.mark.parametrize("implicit", [False, True])
async def test_implicit_table_quote_and_comparison(
    desk: AsyncClient, store: Store, owner: Principal, quote: str, implicit: bool,
) -> None:
    marker = "😀"
    rows = [
        "<table><tr><td", f'rowspan="2">{marker}', "> 2</td><td>乙</td></tr>",
        "<tr><td>丙</td></tr></table>",
    ]
    text = "\r\n".join(quote + s for s in rows)
    if implicit:
        text = text.replace("</td>", "").replace("</tr>", "")
    saved = await admit(desk, store, await prepare(desk, pasted(text)))
    block, = (await read(desk, saved))["blocks"]
    assert block["table"]["grid"] == [[1, 2], [1, 3]]
    result = build(store, owner, saved)
    await verify(desk, saved, result)
    chunk, = result.chunks
    assert chunk.text.split() == [marker, ">", "2", "乙", "丙"]


@pytest.mark.parametrize("quote", ["> ", ">>", ">\t> "])
async def test_implicit_table_literal_quote(
    desk: AsyncClient, store: Store, owner: Principal, quote: str,
) -> None:
    literal = ">"
    text = f"{quote}<table><tr><td>\n{quote}{literal}\n{quote}</table>"
    saved = await admit(desk, store, await prepare(desk, pasted(text)))
    result = build(store, owner, saved)
    await verify(desk, saved, result)
    chunk, = result.chunks
    part, = chunk.parts
    expected = len(text.splitlines()[0].encode()) + 1 + len(quote.encode())
    assert part.text.strip() == literal
    assert part.start + part.text.index(literal) == expected


@pytest.mark.parametrize("implicit", [True, False])
async def test_implicit_table_row_headers(
    desk: AsyncClient, store: Store, owner: Principal, implicit: bool,
) -> None:
    group, row, number = "甲" * (TARGET + 9), "乙", "数" * (TARGET + 9)
    body = (
        f'<table><tr><th scope="row" colspan="2">{group}</th></tr>'
        f'<tr><th scope="row">{row}</th><td>{number}</td></tr></table>'
    )
    if implicit:
        for tag in ("th", "td", "tr"):
            body = body.replace(f"</{tag}>", "")
    saved = await admit(desk, store, await prepare(desk, pasted(body)))
    manifest = build(store, owner, saved)
    await verify(desk, saved, manifest)
    assert not manifest.excluded
    assert [c.text for c in manifest.chunks] == [group, f"{row}\n{number}"]


@pytest.mark.parametrize("data", ["<tr hidden><td>隐", "<tr><td>", "<tr><td><img>"])
async def test_implicit_table_only_visible_header(
    desk: AsyncClient, store: Store, owner: Principal, data: str,
) -> None:
    header = new_id()
    table = f"<table><tr><th>{header}{data}</table>"
    saved = await admit(desk, store, await prepare(desk, pasted(table)))
    manifest = build(store, owner, saved)
    await verify(desk, saved, manifest)
    chunk, = manifest.chunks
    assert chunk.text == header


async def test_code_and_ocr_layers(
    tmp_path: Path, library_app: FastAPI, desk: AsyncClient,
    store: Store, owner: Principal,
) -> None:
    fx = await code_task(tmp_path)
    library_app.state.task_manager = fx.manager
    item = await prepare(desk, fx.request(2).model_dump())
    saved = await admit(desk, store, item)
    result = build(store, owner, saved)
    await verify(desk, saved, result)
    original = fx.sample.result.parent / "right/files/src/m.py"
    assert result.count == 1
    assert result.chunks[0].text == original.read_text().rstrip("\n")
    assert not result.figures


@pytest.mark.parametrize("keep", [True, False])
async def test_figures(
    tmp_path: Path, library_app: FastAPI, desk: AsyncClient, store: Store,
    owner: Principal, keep: bool,
) -> None:
    fx = fixture_task(tmp_path)
    library_app.state.task_manager = fx.manager
    family = 4
    for n in (1, 2):
        path = fx.sample.result.parent / "images" / f"{family}-{n}.png"
        path.write_bytes(figure(family, n))
    rows = [source(family, i) for i in (23, 24, 25, 26)]
    extra = f"![](images/{family}-1.png)"
    rows.extend([extra, extra])
    body = "".join(rows) + "\n\n" + extra
    assert await fx.manager.update_result_markdown(fx.task.task_id, 0, body) is None
    item = await prepare(desk, fx.request().model_dump())
    saved = await admit(desk, store, item, keep=keep)
    result = build(store, owner, saved)
    await verify(desk, saved, result)
    assert result.count == 1
    a, b, copy, missing, adjacent, twin, only = result.figures
    assert adjacent.end == twin.start
    assert adjacent.attachment == twin.attachment == a.attachment
    assert a.caption == b.caption
    assert a.caption != copy.caption
    assert a.start != copy.start
    assert a.block == copy.block == b.block
    assert missing.attachment is None
    assert missing.reason == "UNAVAILABLE"
    assert not only.caption
    assert only.block != a.block
    if keep:
        assert a.attachment == copy.attachment == only.attachment
        assert a.attachment
        assert b.attachment
        assert a.attachment != b.attachment
        assert only.reason == "NO_CAPTION"
    else:
        assert all(not img.attachment for img in result.figures)
    for image, row in zip(result.figures, [*rows, extra], strict=True):
        assert body.encode()[image.start:image.end].decode() == row[row.index("!"):]
    assert extra not in result.chunks[0].text


@pytest.mark.parametrize(("prefix", "literal"), [
    ("试验A<B且C>D。", True), (r"\<span hidden>", True),
    ("<https://example.invalid>", True),
    ('<picture><source hidden srcset="x"></picture>', False),
    ("<col hidden>", False),
])
async def test_visible_markdown(
    desk: AsyncClient, store: Store, owner: Principal, prefix: str, literal: bool,
) -> None:
    tail = new_id()
    text = f"{prefix}\n\n{tail}"
    saved = await admit(desk, store, await prepare(desk, pasted(text)))
    result = build(store, owner, saved)
    await verify(desk, saved, result)
    visible = "\n".join(c.text for c in result.chunks)
    assert tail in visible
    assert (prefix in visible) == literal


async def test_hidden_void_images(
    tmp_path: Path, library_app: FastAPI, desk: AsyncClient, store: Store,
    owner: Principal,
) -> None:
    fx = fixture_task(tmp_path)
    library_app.state.task_manager = fx.manager
    name = "images/a.png"
    (fx.sample.result.parent / name).write_bytes(figure(4, 1))
    hidden = new_id()
    tail = new_id()
    rows = [f'<img {attr} alt="{hidden}" src="{name}">' for attr in (
        "hidden", 'aria-hidden="true"', 'style="display:none"',
    )]
    rows += [
        f"<div hidden>{rows[0]}{hidden}</div>",
        f'> <img\n> hidden alt="{hidden}" src="{name}">',
        f'<img alt="{tail}" src="{name}">', tail,
    ]
    text = "\n\n".join(rows)
    assert await fx.manager.update_result_markdown(fx.task.task_id, 0, text) is None
    saved = await admit(desk, store, await prepare(desk, fx.request().model_dump()))
    result = build(store, owner, saved)
    await verify(desk, saved, result)
    image, = result.figures
    assert image.caption == tail
    assert image.attachment
    assert text.encode()[image.start:image.end].decode() == rows[-2]
    assert any(tail in c.text for c in result.chunks)
    assert all(hidden not in c.text for c in result.chunks)


@pytest.mark.parametrize(("prefix", "tag"), [("> 可见", "span"), ("> > ", "div")])
async def test_quoted_multiline_html(
    desk: AsyncClient, store: Store, owner: Principal, prefix: str, tag: str,
) -> None:
    hidden, tail = new_id(), new_id()
    quote = "> " * prefix.count(">")
    text = f"{prefix}<{tag}\r\n{quote}hidden>{hidden}</{tag}>{tail}"
    saved = await admit(desk, store, await prepare(desk, pasted(text)))
    result = build(store, owner, saved)
    await verify(desk, saved, result)
    visible = "\n".join(c.text for c in result.chunks)
    assert hidden not in visible
    assert tail in visible


@pytest.mark.parametrize("keep", [True, False])
async def test_cross_chapter_image_reference(
    tmp_path: Path, library_app: FastAPI, desk: AsyncClient, store: Store,
    owner: Principal, keep: bool,
) -> None:
    fx = fixture_task(tmp_path)
    library_app.state.task_manager = fx.manager
    name = "images/a&amp;.png"
    (fx.sample.result.parent / name).write_bytes(figure(4, 1))
    other = "images/a&.png"
    (fx.sample.result.parent / other).write_bytes(figure(4, 2))
    refs = [
        "![示例][图　例]", "![缺][另]", "![外][站]",
        "![同][图\u00a0例]", "![异][图 例]", "![空][无]",
        f"![y]({other})",
    ]
    first = f"    😀 {' '.join(refs)} 后文"
    text = (
        f"1. 首段\n\n{first}\n\n# 第二章\n\n[图　例]: images/a&amp;amp;.png\n"
        f"[图 例]: {other}\n[图\u00a0例]: images/a&amp;amp;.png\n"
        "[另]: images/b.png\n[站]: https://example.invalid/x.png\n[无]: <>"
    )
    assert await fx.manager.update_result_markdown(fx.task.task_id, 0, text) is None
    item = await prepare(desk, fx.request().model_dump())
    saved = await admit(desk, store, item, keep=keep)
    page = await read(desk, saved, around="first")
    head, block = page["blocks"]
    assert "image_nodes" not in head
    assert block["text"] == first
    assert block["kind"] == "paragraph"
    anchors = {a["anchor_id"]: a["detail"]["name"] for a in block["anchors"]
               if a["kind"] == "attachment"}
    assert set(anchors.values()) == ({name, other} if keep else set())
    nodes = block["image_nodes"]
    if keep:
        # 同名同一行也要保持原文顺序，不能重复指向最后一个锚点。
        assert list(anchors.values()) == [name, name, other, other]
        assert [n["anchor_id"] for n in nodes if "anchor_id" in n] == list(anchors)
    for node, ref in zip(nodes, refs, strict=True):
        raw = text.encode()[node["start"]:node["end"]]
        assert raw.decode() == ref
        assert node["alt"] == ref[2:ref.index("]")]
        if keep and ref in (refs[0], refs[3], refs[4], refs[6]):
            expected = other if ref in (refs[4], refs[6]) else name
            assert anchors[node["anchor_id"]] == expected
        else:
            assert set(node) == {"start", "end", "alt"}
    single = await read(desk, saved, block_id=block["block_id"])
    assert single["blocks"] == [block]
    result = build(store, owner, saved)
    assets = {a["name"]: a["ref"]["id"] for a in page["units"][0]["assets"]}
    for node in nodes:
        if "anchor_id" in node:
            image, = [f for f in result.figures if f.start == node["start"]]
            assert image.end == node["end"]
            assert image.attachment == assets[anchors[node["anchor_id"]]]
    if not keep:
        assert all(f.attachment is None for f in result.figures)


@pytest.mark.parametrize("syntax", [
    "(images/a.png)", "[图 例]", "[图　例]",
])
async def test_only_visible_alt_becomes_caption(
    tmp_path: Path, library_app: FastAPI, desk: AsyncClient, store: Store,
    owner: Principal, syntax: str,
) -> None:
    fx = fixture_task(tmp_path)
    library_app.state.task_manager = fx.manager
    name = "images/a.png"
    (fx.sample.result.parent / name).write_bytes(figure(4, 1))
    secret = new_id()
    alt = f"图<!--{secret}--><span hidden>{secret}</span>**注**"
    text = f"![{alt}]{syntax} 后文\n\n[图 例]: {name}"
    assert await fx.manager.update_result_markdown(fx.task.task_id, 0, text) is None
    saved = await admit(desk, store, await prepare(desk, fx.request().model_dump()))
    result = build(store, owner, saved)
    await verify(desk, saved, result)
    visible = "".join(c.text for c in result.chunks)
    assert "后文" in visible
    assert secret not in visible
    page = await read(desk, saved)
    nodes = page["blocks"][0].get("image_nodes", [])
    if syntax == "[图　例]":
        assert not result.figures
        assert not nodes
    else:
        image, = result.figures
        assert image.caption == "图注"
        assert image.attachment
        assert [n["alt"] for n in nodes] == [image.caption]


async def test_unavailable_image_still_owns_its_alt_and_hidden_text(
    desk: AsyncClient, store: Store, owner: Principal,
) -> None:
    secret = new_id()
    alt = f"示例 `<span>` &amp; \\<字面量><!--{secret}--><span hidden>{secret}</span>"
    refs = [f"![{alt}]{suffix}" for suffix in ("()", "(<>)", "[空]")]
    text = " ".join(refs) + " 尾\n\n[空]: <>"
    preview = await prepare(desk, pasted(text))
    saved = await admit(desk, store, preview)
    page = await read(desk, saved)
    result = build(store, owner, saved)
    await verify(desk, saved, result)
    assert all(secret not in c.text for c in result.chunks)
    assert [f.reason for f in result.figures] == ["UNAVAILABLE"] * len(refs)
    nodes = page["blocks"][0]["image_nodes"]
    assert len(nodes) == len(refs)
    assert preview["units"][0]["image_alts"] == nodes
    for node, image in zip(nodes, result.figures, strict=True):
        assert node["alt"] == image.caption == "示例 <span> & <字面量>"
        assert "anchor_id" not in node


@pytest.mark.parametrize(("prefix", "tag", "end"), [
    ("前<ul>", "li", "</ul>"),
    ("<table><caption>表一\n\n标题</caption><tr>", "td", "</tr></table>"),
])
@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("reference", [False, True])
async def test_mixed_scope_from_preview_to_fixed_anchors_and_chunks(
    tmp_path: Path, library_app: FastAPI, desk: AsyncClient, store: Store,
    owner: Principal, prefix: str, tag: str, end: str, *,
    explicit: bool, reference: bool,
) -> None:
    fx = fixture_task(tmp_path)
    library_app.state.task_manager = fx.manager
    name, asset = "images/a.png", figure(4, 1)
    (fx.sample.result.parent / name).write_bytes(asset)
    secret, label = new_id(), "图　例"
    target = f"[{label}]" if reference else f"({name})"
    close = f"</{tag}>" if explicit else ""
    image = f'<img src="{name}" alt="保留">'
    text = (f"{prefix}<{tag} hidden>{secret}\n\n{secret}![内]{target}\n\n"
            f"# {secret}\n\n{close}<{tag}>可见😀{image}{close}{end}\n\n# 后章\n\n尾")
    if reference:
        text = "\ufeff" + (text + f"\n\n[{label}]: {name}").replace("\n", "\r\n")
    data = text.encode()
    assert await fx.manager.update_result_markdown(fx.task.task_id, 0, text) is None
    preview = await prepare(desk, fx.request().model_dump())
    unit, = preview["units"]
    assert unit["text"].encode() == data
    assert unit["hidden_ranges"][0] == {
        "start": data.index(f"<{tag} hidden>".encode()),
        "end": data.index(f"<{tag}>可见".encode()),
    }
    original, = unit["image_alts"]
    assert original["asset_id"]
    saved = await admit(desk, store, preview)
    page = await read(desk, saved)
    blocks = page["blocks"]
    for block in blocks:
        span = block["span"]
        assert data[span["start"]:span["end"]].decode() == block["text"]
    fixed, = [node for b in blocks for node in b.get("image_nodes", [])]
    assert fixed["anchor_id"]
    # 跨段 HTML 表作为一块保存，列表中相同的原文则有独立标题块。
    hidden_heading = next(b for b in blocks if f"# {secret}" in b["text"])
    chapter = await read(desk, saved, around=hidden_heading["block_id"], limit="1")
    assert chapter["chapters"] == []
    last = await read(desk, saved, around=blocks[-1]["block_id"], limit="1")
    assert [c["title"] for c in last["chapters"]] == ["# 后章"]
    manifest = build(store, owner, saved)
    await verify(desk, saved, manifest)
    body = "".join(c.text for c in manifest.chunks)
    assert secret not in body
    assert name not in body
    assert all(t in body for t in ("可见😀", "后章", "尾"))
    found, = manifest.figures
    assert found.attachment
    assert found.caption == "保留"
    actual = await desk.get(
        f"{url(saved)}/assets/{found.attachment}", params={"role": "attachment"},
    )
    assert actual.content == asset
    for node in (original, fixed):
        assert (node["start"], node["end"]) == (found.start, found.end)
        assert data[found.start:found.end].decode() == image


@pytest.mark.parametrize(("parent", "tag", "end"), [
    ("<ul>", "li", "</ul>"),
    ("<table><tr>", "td", "</tr></table>"),
    ("<div>", "p", "</div>"),
])
@pytest.mark.parametrize("explicit", [True, False])
async def test_implicit_close_across_stage_outline_and_manifest(
    tmp_path: Path, library_app: FastAPI, desk: AsyncClient, store: Store,
    owner: Principal, parent: str, tag: str, end: str, *, explicit: bool,
) -> None:
    fx = fixture_task(tmp_path)
    library_app.state.task_manager = fx.manager
    name, asset = "images/a.png", figure(4, 1)
    (fx.sample.result.parent / name).write_bytes(asset)
    secret, visible, heading, tail = new_id(), "可见😀", "# 后章", "尾"
    caption = new_id()
    image = f"![{caption}]({name})"
    close = f"</{tag}>"
    hidden = f'<{tag} hidden>{secret}<img alt="{secret}" src="{name}">'
    if explicit:
        hidden += close
    lead = f"{parent}{hidden}<{tag}>{visible}{close}{end}"
    text = f"{lead}\n\n{heading}\n\n{tail} {image}"
    assert await fx.manager.update_result_markdown(fx.task.task_id, 0, text) is None
    preview = await prepare(desk, fx.request().model_dump())
    unit, = preview["units"]
    assert unit["text"] == text
    raw = text.encode()
    start = len(parent.encode())
    assert unit["hidden_ranges"] == [
        {"start": start, "end": start + len(hidden.encode())},
    ]
    node, = unit["image_alts"]
    assert node["alt"] == caption
    path = f"staged-documents/{preview['stage_id']}/assets/{node['asset_id']}"
    assert (await desk.get(path)).content == asset
    saved = await admit(desk, store, preview)
    blocks = (await read(desk, saved))["blocks"]
    first, title, last = blocks
    assert first["text"] == lead
    assert "image_nodes" not in first
    assert first["hidden_ranges"] == unit["hidden_ranges"]
    page = await read(desk, saved, around=last["block_id"], limit="1")
    chapter, = page["chapters"]
    assert (chapter["block_id"], chapter["title"]) == (title["block_id"], heading)
    fixed, = last["image_nodes"]
    assert fixed["anchor_id"]
    manifest = build(store, owner, saved)
    await verify(desk, saved, manifest)
    assert [c.text.strip() for c in manifest.chunks] == [visible, heading, tail]
    found, = manifest.figures
    assert found.caption == caption
    assert found.reason is None
    for item in (node, fixed):
        assert (item["start"], item["end"]) == (found.start, found.end)
        assert raw[item["start"]:item["end"]].decode() == image
    actual = await desk.get(
        f"{url(saved)}/assets/{found.attachment}", params={"role": "attachment"},
    )
    assert actual.status_code == 200
    assert actual.content == asset


@pytest.mark.parametrize("attribute", [
    "hidden", 'aria-hidden="true"', 'style="display:none"',
])
async def test_hidden_and_visible_occurrences_share_one_asset(
    tmp_path: Path, library_app: FastAPI, desk: AsyncClient, store: Store,
    owner: Principal, attribute: str,
) -> None:
    fx = fixture_task(tmp_path)
    library_app.state.task_manager = fx.manager
    name = "images/a.png"
    (fx.sample.result.parent / name).write_bytes(figure(4, 1))
    hidden = f"<span\n> {attribute}>![x][图] ![内]({name})</span>"
    text = f"> 😀可见{hidden}尾 ![y][图]\n\n[图]: {name}"
    assert await fx.manager.update_result_markdown(fx.task.task_id, 0, text) is None
    preview = await prepare(desk, fx.request().model_dump())
    saved = await admit(desk, store, preview)
    result = build(store, owner, saved)
    await verify(desk, saved, result)
    image, = result.figures
    assert image.caption == "y"
    assert image.attachment
    page = await read(desk, saved)
    block = page["blocks"][0]
    anchors = [a["anchor_id"] for a in block["anchors"] if a["kind"] == "attachment"]
    assert block["image_nodes"] == [{
        "alt": "y", "start": image.start, "end": image.end, "anchor_id": anchors[-1],
    }]
    span, = block["hidden_ranges"]
    assert text.encode()[span["start"]:span["end"]].decode() == hidden
    first, definition = preview["units"][0]["hidden_ranges"]
    assert first == span
    assert text.encode()[definition["start"]:definition["end"]].decode() == (
        text.splitlines()[-1]
    )


async def test_whitespace_labels_and_indented_html_in_one_unit(
    tmp_path: Path, library_app: FastAPI, desk: AsyncClient, store: Store,
    owner: Principal,
) -> None:
    fx = fixture_task(tmp_path)
    library_app.state.task_manager = fx.manager
    for i, name in enumerate(("images/a.png", "images/b.png")):
        (fx.sample.result.parent / name).write_bytes(figure(4, i + 1))
    text = (
        '1. 首段\n\n    <img alt="y" src="images/b.png">\n\n'
        '![甲][　] ![乙][\u00a0] 尾\n\n[　]: images/a.png\n[\u00a0]: images/b.png'
    )
    assert await fx.manager.update_result_markdown(fx.task.task_id, 0, text) is None
    saved = await admit(desk, store, await prepare(desk, fx.request().model_dump()))
    page = await read(desk, saved)
    result = build(store, owner, saved)
    await verify(desk, saved, result)
    assert page["blocks"][1]["kind"] == "html_block"
    assert [f.caption for f in result.figures] == ["y", "甲", "乙"]
    ids = {a["name"]: a["ref"]["id"] for a in page["units"][0]["assets"]}
    assert [f.attachment for f in result.figures] == [
        ids[f"images/{key}.png"] for key in "bab"
    ]
    assert [n["alt"] for n in page["blocks"][2]["image_nodes"]] == ["甲", "乙"]
    assert all("images/" not in c.text for c in result.chunks)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("form", ["normal", "bom", "note"])
async def test_merged_page_bytes_match_reader_and_manifest_in_both_orders(
    tmp_path: Path, library_app: FastAPI, desk: AsyncClient, store: Store,
    owner: Principal, reverse: bool, form: str,
) -> None:
    """逐页复用同一文件名，按输入图像的摘要验证最终附件，不能靠数量或路径判断。"""
    fx = fixture_task(tmp_path)
    library_app.state.task_manager = fx.manager
    root = fx.sample.result.parent
    names = ["alpha", "beta"]
    if reverse:
        names.reverse()
    pages = []
    expected = []
    for name in names:
        crop = root / f"{name}_OCR/images/0.png"
        crop.parent.mkdir(parents=True)
        crop.write_bytes(figure(4, 1 if name == "alpha" else 2))
        expected.append(digest(crop.read_bytes()))
        body = f"{name}\n\n![图　例][]\n\n[图　例]: images/0.png"
        if form == "bom":
            body = "\ufeff[图　例]: images/0.png\r\n\r\n![图　例][]"
        elif form == "note":
            body = (f"[^{name}]: {name}\n\n    ![图<!--备注-->][图　例]"
                    "\n\n[图　例]: images/0.png")
        pages.append(PageOCR(Path(name + ".png"), (1, 1), body))
    stream = IncrementalMerger(DedupConfig())
    for page in pages:
        stream.add_page(page)
    batch = PageDeduplicator(DedupConfig()).merge_all_pages(pages)
    assert stream.get_markdown() == batch.markdown
    text, _ = Renderer.resolve_images(batch.markdown, root)
    assert await fx.manager.update_result_markdown(fx.task.task_id, 0, text) is None
    saved = await admit(desk, store, await prepare(desk, fx.request().model_dump()))
    page_data = await read(desk, saved)
    assets = {a["name"]: a["ref"] for a in page_data["units"][0]["assets"]}
    targets = {
        a["anchor_id"]: assets[a["detail"]["name"]]
        for b in page_data["blocks"] for a in b["anchors"] if a["kind"] == "attachment"
    }
    refs = [targets[n["anchor_id"]]
            for b in page_data["blocks"] for n in b.get("image_nodes", [])]
    assert [ref["sha256"] for ref in refs] == expected
    manifest = build(store, owner, saved)
    await verify(desk, saved, manifest)
    assert [f.attachment for f in manifest.figures] == [ref["id"] for ref in refs]


async def test_cross_block_hidden_image_on_single_block_read(
    tmp_path: Path, library_app: FastAPI, desk: AsyncClient, store: Store,
    owner: Principal,
) -> None:
    fx = fixture_task(tmp_path)
    library_app.state.task_manager = fx.manager
    name = "images/a.png"
    (fx.sample.result.parent / name).write_bytes(figure(4, 1))
    inside = f"![内][图] ![直]({name})"
    text = f"<div hidden>\n\n{inside}\n\n</div>\n\n![外][图]\n\n[图]: {name}"
    assert await fx.manager.update_result_markdown(fx.task.task_id, 0, text) is None
    saved = await admit(desk, store, await prepare(desk, fx.request().model_dump()))
    page = await read(desk, saved)
    block, = [b for b in page["blocks"] if b["text"] == inside]
    single = await read(desk, saved, block_id=block["block_id"])
    assert single["blocks"] == [block]
    assert "image_nodes" not in block
    assert block["hidden_ranges"] == [
        {"start": block["span"]["start"], "end": block["span"]["end"]},
    ]
    image, = build(store, owner, saved).figures
    assert image.caption == "外"


@pytest.mark.parametrize(("before", "after"), [
    ("\ufeff首😀", ""), ("> 首😀", ""), ("1. 首😀", ""),
    ("| 表头 |\r\n|---|\r\n| 首😀", " |"), ("[^n]: ", ""),
    ("[^n]: 首\r\n\r\n    次段😀", ""),
    ("[^n]: 首\r\n\r\n\t次段😀", ""),
    ("> - [^n]: 首\r\n>\r\n>       次段😀", ""),
    ("- > [^n]: 首\r\n  >\r\n  >     次段😀", ""),
])
@pytest.mark.parametrize("syntax", ["direct", "reference", "html"])
async def test_reader_and_chunks_agree_on_occurrence(
    tmp_path: Path, library_app: FastAPI, desk: AsyncClient, store: Store,
    owner: Principal, syntax: str, before: str, after: str,
) -> None:
    fx = fixture_task(tmp_path)
    library_app.state.task_manager = fx.manager
    name, caption, secret, tail = "images/a.png", "图😀", new_id(), "尾😀"
    content = figure(4, 1)
    (fx.sample.result.parent / name).write_bytes(content)
    if syntax == "html":
        visible = f'<img alt="{caption}" src="{name}">'
        hidden = f'<img hidden alt="{secret}" src="{name}">'
    else:
        target = "[图　例]" if syntax == "reference" else f"({name})"
        visible = f"![{caption}<!--{secret}-->]{target}"
        hidden = f"<span hidden>{visible}</span>"
    text = (f"{before}{hidden}{tail}{visible}{after}\r\n\r\n"
            f"[图　例]: {name}\r\n\r\n引用[^n]")
    assert await fx.manager.update_result_markdown(fx.task.task_id, 0, text) is None
    preview = await prepare(desk, fx.request().model_dump())
    unit = preview["units"][0]
    data = unit["text"].encode()
    staged, = unit["image_alts"]
    span, definition = unit["hidden_ranges"]
    assert data[definition["start"]:definition["end"]].decode() == text.splitlines()[-3]
    assert data[span["start"]:span["end"]].decode() == hidden
    assert data[span["end"]:staged["start"]].decode() == tail
    assert data[staged["start"]:staged["end"]].decode() == visible
    stage_asset, = [a for a in unit["assets"] if a["name"] == name]
    assert staged["asset_id"] == stage_asset["ref"]["id"]
    assert stage_asset["ref"]["sha256"] == digest(content)
    saved = await admit(desk, store, preview)
    page = await read(desk, saved)
    block, = [b for b in page["blocks"] if b.get("image_nodes")]
    fixed, = block["image_nodes"]
    assert block["hidden_ranges"] == [span]
    assert block["text"].encode() == data[block["span"]["start"]:block["span"]["end"]]
    anchors = [a for a in block["anchors"] if a["kind"] == "attachment"]
    assert len(anchors) == 2
    assert fixed["anchor_id"] == anchors[-1]["anchor_id"]
    result = build(store, owner, saved)
    await verify(desk, saved, result)
    image, = result.figures
    assert image.attachment
    assert image.block == block["block_id"]
    assert image.caption == staged["alt"] == fixed["alt"] == caption
    assert image.start == staged["start"] == fixed["start"]
    assert image.end == staged["end"] == fixed["end"]
    asset, = [a for a in page["units"][0]["assets"] if a["name"] == name]
    assert asset["ref"]["id"] == image.attachment
    assert asset["ref"]["sha256"] == digest(content)
    chunks = "".join(c.text for c in result.chunks)
    assert tail in chunks
    assert not any(x in chunks for x in (secret, caption, name))


@pytest.mark.parametrize("space", [" ", "　", "\u00a0"])
async def test_footnote_body_cannot_become_reference_destination(
    desk: AsyncClient, store: Store, owner: Principal, space: str,
) -> None:
    secret = new_id()
    caption, tail = "图", "正文尾"
    label = f"[图{space}例]"
    src = f"![{caption}<!--{secret}-->]{label}"
    note = f"[^n]: {src}"
    other = f"[^a]: 注<!--{secret}-->{tail}"
    text = f"{note}\n\n{label}: images/a.png\n\n{other}\n\n引用[^n]"
    preview = await prepare(desk, pasted(text))
    saved = await admit(desk, store, preview)
    page = await read(desk, saved)
    notes = [b for b in page["blocks"] if b["kind"] == "footnote"]
    assert [b["text"] for b in notes] == [note, other]
    assert notes[0]["image_nodes"] == preview["units"][0]["image_alts"]
    definition, comment = preview["units"][0]["hidden_ranges"]
    assert text.encode()[definition["start"]:definition["end"]].decode() == (
        text.splitlines()[2]
    )
    assert notes[1]["hidden_ranges"] == [comment]
    result = build(store, owner, saved)
    await verify(desk, saved, result)
    image, = result.figures
    assert image.caption == caption
    assert image.reason == "UNAVAILABLE"
    assert text.encode()[image.start:image.end].decode() == src
    chunks = "".join(c.text for c in result.chunks)
    assert tail in chunks
    assert secret not in chunks


@pytest.mark.parametrize("syntax", [
    '<img alt="图注" src="">', '<img src=" " alt="图注">', '<img alt="图注">',
    "![图注]()", "![图注](<>)",
])
async def test_empty_target_occurrence_is_not_a_delivery_image(
    desk: AsyncClient, store: Store, owner: Principal, syntax: str,
) -> None:
    tail = new_id()
    text = f"<span hidden>{syntax}</span>{tail}{syntax}"
    assert not list(placed_images(text))
    placed = list(placed_images(text, for_reading=True))
    assert len(placed) == 2
    assert all(not path for _, _, _, path, _ in placed)
    preview = await prepare(desk, pasted(text))
    saved = await admit(desk, store, preview)
    page = await read(desk, saved)
    result = build(store, owner, saved)
    image, = result.figures
    assert image.caption == placed[-1][-1]
    assert image.reason == "UNAVAILABLE"
    assert image.end == len(text.encode())
    nodes = [{"start": image.start, "end": image.end, "alt": image.caption}]
    assert preview["units"][0]["image_alts"] == nodes
    assert page["blocks"][0]["image_nodes"] == nodes
    assert "".join(c.text for c in result.chunks) == tail


async def test_visibility_intersects_footnotes_definitions_and_tail(
    desk: AsyncClient, store: Store, owner: Principal,
) -> None:
    secret, tail = new_id(), new_id()
    inside = [f"[^n]: {secret}", f"[ref]: {secret}"]
    text = "\n\n".join(["<div hidden>", *inside, f"{secret}</div>{tail}"])
    preview = await prepare(desk, pasted(text))
    saved = await admit(desk, store, preview)
    page = await read(desk, saved)
    assert [b["kind"] for b in page["blocks"][1:3]] == ["footnote", "text"]
    for block in page["blocks"]:
        span, = block["hidden_ranges"]
        assert span["start"] == block["span"]["start"]
        assert span["end"] == min(block["span"]["end"], len(text[:-len(tail)].encode()))
    result = build(store, owner, saved)
    assert "".join(c.text for c in result.chunks) == tail


@pytest.mark.parametrize("definition", [
    '[a]: images/a.png "备注"',
    '> [a]: images/a.png\r\n>   "备注"',
    '- [a]: images/a.png\r\n  "备注"',
    '[a]: images/a.png\r\n[a]: images/b.png "备注"',
])
async def test_every_definition_has_source_exclusions(
    store: Store, desk: AsyncClient, owner: Principal, definition: str,
) -> None:
    before, tail = "前😀", "尾😀"
    original = f"\ufeff{before}\r\n\r\n{definition}\r\n\r\n{tail}"
    preview = await prepare(desk, pasted(original))
    unit = preview["units"][0]
    # 粘贴入口保留原件，阅读坐标按已去 BOM、统一换行的阅读稿计算。
    assert unit["assets"][0]["ref"]["sha256"] == digest(original.encode())
    text = original.removeprefix("\ufeff").replace("\r\n", "\n")
    assert unit["text"].encode() == text.encode()
    saved = await admit(desk, store, preview)
    blocks = (await read(desk, saved))["blocks"]
    masked = [text.encode()[r["start"]:r["end"]].decode()
              for r in unit["hidden_ranges"]]
    assert "\n".join(masked) == definition.replace("\r\n", "\n")
    assert masked == [b["text"] for b in blocks if b["kind"] == "text"]
    assert unit["hidden_ranges"] == [
        r for b in blocks for r in b.get("hidden_ranges", [])
    ]
    result = build(store, owner, saved)
    await verify(desk, saved, result)
    assert [p.text for c in result.chunks for p in c.parts] == [before, tail]


@pytest.mark.parametrize("prefix", ["", "> "])
@pytest.mark.parametrize("first", ["fence", "definition"])
async def test_first_footnote_child_owns_its_syntax(
    tmp_path: Path, library_app: FastAPI, desk: AsyncClient, store: Store,
    owner: Principal, first: str, prefix: str,
) -> None:
    fx = fixture_task(tmp_path)
    library_app.state.task_manager = fx.manager
    example, real = "images/a.png", "images/b.png"
    contents = [figure(4, i) for i in (1, 2)]
    for name, data in zip([example, real], contents, strict=True):
        (fx.sample.result.parent / name).write_bytes(data)
    secret, tail, caption = new_id(), "尾😀", "真图"
    sample = f"![示例]({example})"
    if first == "fence":
        child = f"\x60\x60\x60md\n    {sample}\n    \x60\x60\x60"
        image = f"![{caption}]({real})"
    else:
        child = f'[r]: {real} "{secret}"'
        image = f"![{caption}][r]"
    note = f"[^n]: {child}\n\n    <span hidden>{secret}</span>{tail} {image}"
    text = "\r\n".join(prefix + line for line in note.splitlines()) + "\r\n\r\n引用[^n]"
    assert await fx.manager.update_result_markdown(fx.task.task_id, 0, text) is None
    preview = await prepare(desk, fx.request().model_dump())
    saved = await admit(desk, store, preview)
    blocks = (await read(desk, saved))["blocks"]
    result = build(store, owner, saved)
    await verify(desk, saved, result)
    fig, = result.figures
    staged, = preview["units"][0]["image_alts"]
    fixed, = [n for b in blocks for n in b.get("image_nodes", [])]
    assert staged["alt"] == fixed["alt"] == fig.caption == caption
    assert fig.start == staged["start"] == fixed["start"]
    assert fig.end == staged["end"] == fixed["end"]
    assert text.encode()[fig.start:fig.end].decode() == image
    assert blocks[0]["kind"] == ("fence" if first == "fence" else "text")
    actual = [a["ref"]["sha256"] for a in preview["units"][0]["assets"]
              if a["ref"]["id"] == staged["asset_id"]]
    assert actual == [digest(contents[1])]
    visible = "".join(c.text for c in result.chunks)
    assert secret not in visible
    assert tail in visible
    if first == "fence":
        assert sample in visible
    else:
        assert real not in visible


async def test_inline_styles_apply_to_body_and_each_occurrence(
    store: Store, desk: AsyncClient, owner: Principal,
) -> None:
    secret, visible, caption = new_id(), new_id(), "图"
    image = f'![{caption}<i style="opacity:0">{secret}</i>](images/a.png)'
    hidden = f'<span style="opacity:0">{secret}{image}</span>'
    normal = f'<span style="--display:none">{visible}{image}</span>'
    table = (f'<table><tr style="visibility:collapse"><td>{secret}</td></tr>'
             f'<tr><td>{visible}</td></tr></table>')
    text = f"{hidden}{normal}\n\n{table}"
    preview = await prepare(desk, pasted(text))
    saved = await admit(desk, store, preview)
    blocks = (await read(desk, saved))["blocks"]
    staged, = preview["units"][0]["image_alts"]
    fixed, = [n for b in blocks for n in b.get("image_nodes", [])]
    result = build(store, owner, saved)
    await verify(desk, saved, result)
    fig, = result.figures
    assert staged == fixed == {"start": fig.start, "end": fig.end, "alt": caption}
    assert fig.caption == caption
    assert fig.start == len(text[:text.rindex(image)].encode())
    body = "".join(c.text for c in result.chunks)
    assert body.count(visible) == 2
    assert secret not in body


async def test_hidden_and_indentation(
    desk: AsyncClient, store: Store, owner: Principal,
) -> None:
    data = new_id()
    code = "    " + new_id()
    literal = f"[x]({new_id()})"
    text = (
        f"首段<!-- {data}>{data[-3:]}-->\n\n<span hidden>{data}</span>\n\n"
        f"[证据](https://example.invalid/{data})\n\n"
        f"<div style='display:none'>\n\n~~~\n{data}\n~~~\n\n</div>\n\n"
        f"<script>{data}</script>\n\n~~~python\n{code}\n\n{literal}\n~~~\n\n<!-- {data}"
    )
    saved = await admit(desk, store, await prepare(desk, pasted(text)))
    result = build(store, owner, saved)
    await verify(desk, saved, result)
    assert result.excluded
    assert all(data not in c.text for c in result.chunks)
    assert all(data[-3:] + "-->" not in c.text for c in result.chunks)
    assert any(code + "\n\n" + literal in c.text for c in result.chunks)


@pytest.mark.parametrize(("source", "body"), [
    ("~~~\n~~~", ""),
    ("> ~~~txt\n>     \n> ~~~", ""),
    ("- ~~~txt\n  \n  ~~~", ""),
    ("~~~py\n" + "x" * TARGET + "\n~~~", "x" * TARGET),
    ("~~~txt\n<img hidden src=a>", "<img hidden src=a>"),
    ("~~~\n***\n~~~", "***"),
])
async def test_only_fence_content_is_body(
    desk: AsyncClient, store: Store, owner: Principal, source: str, body: str,
) -> None:
    item = await prepare(desk, pasted(source))
    saved = await admit(desk, store, item)
    result = build(store, owner, saved)
    await verify(desk, saved, result)
    assert not result.figures
    assert len(result.chunks) == int(bool(body))
    if body:
        assert body in result.chunks[0].text


async def test_oversized_header(
    desk: AsyncClient, store: Store, owner: Principal,
) -> None:
    header = "标" * (LIMIT + 1)
    text = f"|{header}|\n|---|\n|1|"
    saved = await admit(desk, store, await prepare(desk, pasted(text)))
    manifest = build(store, owner, saved)
    assert not manifest.chunks
    assert {gap.reason for gap in manifest.excluded} == {
        "OVERSIZED", "HEADER_WITHOUT_ROW",
    }
    assert {text.encode()[gap.start:gap.end].decode()
            for gap in manifest.excluded} == {header, text[-2]}


async def test_tampered_position(
    desk: AsyncClient, store: Store, owner: Principal,
) -> None:
    saved = await admit(desk, store, await prepare(desk, pasted(new_id())))
    with connect(store.path, write=True) as db:
        db.execute("UPDATE blocks SET position=4")
    with pytest.raises(LibraryError, match="LIBRARY_STORAGE_INVALID"):
        build(store, owner, saved)


async def test_stop_during_build(
    desk: AsyncClient, store: Store, owner: Principal, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from docrestore.library.objects import Holder, Ref

    saved = await admit(desk, store, await prepare(desk, pasted(new_id())))
    original = store.objects.read_many

    def revoke(holder: Holder, refs: list[Ref]) -> Iterator[bytes]:
        for data in original(holder, refs):
            yield data
            removals.stop(
                store, owner, saved["source_id"], saved["revision_id"], new_id(),
            )

    monkeypatch.setattr(store.objects, "read_many", revoke)
    with pytest.raises(LibraryError, match="LIBRARY_NOT_FOUND"):
        build(store, owner, saved)


async def test_cross_page_document(
    tmp_path: Path, library_app: FastAPI, desk: AsyncClient, store: Store,
    owner: Principal,
) -> None:
    fx = fixture_task(tmp_path)
    library_app.state.task_manager = fx.manager
    saved = await admit(desk, store, await prepare(desk, fx.request().model_dump()))
    manifest = build(store, owner, saved)
    await verify(desk, saved, manifest)
    page = await read(desk, saved)
    ids = {part.block for chunk in manifest.chunks for part in chunk.parts}
    pages = {
        a["detail"]["page"] for b in page["blocks"] if b["block_id"] in ids
        for a in b["anchors"] if a["kind"] == "candidate"
    }
    assert pages == set(fx.sample.pages)
