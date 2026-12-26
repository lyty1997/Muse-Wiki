# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: Apache-2.0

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
from docrestore.library import removals
from docrestore.library.contracts import LibraryError, Principal, new_id
from docrestore.library.schema import connect
from docrestore.library.store import Store
from scripts.wiki_c0 import figure, source

from .admit_support import Json, admit, read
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
    page = await read(desk, saved)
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
