# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""固定修订按章定位，验证前后翻页、权限与证据边界。"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from docrestore.library.chunks import build_manifest
from docrestore.library.contracts import Principal, new_id
from docrestore.library.schema import connect
from docrestore.library.store import Store

from .admit_support import admit, read, url
from .stage_support import pasted, prepare


@pytest.mark.parametrize("limit", [1, 4, 25, 100])
async def test_chapter_round_trip(
    store: Store, desk: AsyncClient, limit: int,
) -> None:
    sentences = ["正文 e\u0301，重复片段 👩🏽‍💻" for _ in range(9)]
    md = "\n\n".join(["起始", "# 上篇", "## 重名", *sentences, "## 重名",
                      "内容", "# 尾章", "结束"])
    receipt = await admit(desk, store, await prepare(desk, pasted(md)))
    original = (await read(desk, receipt))["blocks"]
    ids = [b["block_id"] for b in original]
    assert len(ids) == len(set(ids)) == 16
    with connect(store.path) as db:
        before = db.execute("SELECT count(*) FROM cursors").fetchone()[0]
    seen: list[str] = []
    targets: list[tuple[str, str]] = []
    target = "first"
    while target:
        page = await read(desk, receipt, around=target, limit=str(limit))
        current = page["blocks"]
        assert 1 <= len(current) <= limit
        assert page["next_cursor"] is None
        assert page["previous_block_id"] == (seen[-1] if seen else None)
        assert current == original[len(seen):len(seen) + len(current)]
        assert all(b["kind"] != "heading" for b in current[1:])
        assert page["units"][0]["evidence"]["first_line"] == (
            current[0]["span"]["first_line"]
        )
        targets.append((current[0]["block_id"], current[-1]["block_id"]))
        seen.extend(b["block_id"] for b in current)
        target = page["next_block_id"]
        assert len(seen) <= len(ids)
    assert seen == ids
    target = seen[-1]
    for first, last in reversed(targets):
        assert target == last
        page = await read(desk, receipt, around=last, limit=str(limit))
        assert page["blocks"][0]["block_id"] == first
        target = page["previous_block_id"]
    assert target is None
    for position, heading in ((10, 2), (13, 12)):
        page = await read(desk, receipt, around=ids[position], limit=str(limit))
        assert original[position] in page["blocks"]
        assert page["chapters"] == [
            {"block_id": ids[n], "level": level, "title": original[n]["text"]}
            for level, n in enumerate([1, heading], 1)
        ]
    with connect(store.path) as db:
        assert db.execute("SELECT count(*) FROM cursors").fetchone()[0] == before


async def test_chapter_titles_use_visible_text_and_captions(
    store: Store, desk: AsyncClient, owner: Principal,
) -> None:
    secret, visible, alt = new_id(), "可见😀", "图注"
    parent = f"# {visible}<!--{secret}-->![{alt}<!--{secret}-->]()"
    child = f"## {secret}"
    text = f"{parent}\n\n<div hidden>\n\n{child}\n\n</div>\n\n{visible}"
    saved = await admit(desk, store, await prepare(desk, pasted(text)))
    full = (await read(desk, saved))["blocks"]
    assert [b["text"] for b in full if b["kind"] == "heading"] == [parent, child]
    manifest = build_manifest(store, owner, saved["source_id"], saved["revision_id"])
    assert all(secret not in c.text for c in manifest.chunks)
    for target in [full[0], full[-1]]:
        page = await read(desk, saved, around=target["block_id"], limit="1")
        assert [c["title"] for c in page["chapters"]] == [f"# {visible}{alt}"]


@pytest.mark.parametrize("shape", [
    "# {}", "# **{}**", "# [{}](url)", "{}\n---", "# ~{}~", "# ~~{}~~",
])
async def test_chapter_requires_body_or_visible_caption(
    store: Store, desk: AsyncClient, owner: Principal, shape: str,
) -> None:
    secret, caption = new_id(), new_id()
    image = f'<img src="images/a.png" alt="{caption}">'
    title = shape.format(f'<span style="opacity:0">{secret}{image}</span>')
    body = f"{title}\n\n# {image}\n\n# !\n\n# \x60{secret}\x60"
    saved = await admit(desk, store, await prepare(desk, pasted(body)))
    page = await read(desk, saved)
    heads = [b for b in page["blocks"] if b["kind"] == "heading"]
    assert heads[0]["text"] == title
    for head, expected in zip(
        heads, [[], [f"# {caption}"], ["# !"], [f"# \x60{secret}\x60"]], strict=True,
    ):
        window = await read(desk, saved, around=head["block_id"], limit="1")
        assert [c["title"] for c in window["chapters"]] == expected
    result = build_manifest(store, owner, saved["source_id"], saved["revision_id"])
    assert [c.text for c in result.chunks] == [h["text"] for h in heads[2:]]
    assert [f.caption for f in result.figures] == [caption]


async def test_deep_link_is_revision_scoped(store: Store, desk: AsyncClient) -> None:
    first = await admit(desk, store, await prepare(desk, pasted("# 一\n\n同文")))
    old = (await read(desk, first))["blocks"][-1]
    stage = await prepare(desk, pasted("# 二\n\n同文"))
    second = await admit(desk, store, stage, first)
    previous = await read(desk, first, around=old["block_id"])
    assert not previous["current"]
    assert old in previous["blocks"]
    path = url(second) + "/blocks"
    assert (await desk.get(path, params={"around": old["block_id"]})).status_code == 404
    for key in ("cursor", "block_id"):
        reply = await desk.get(path, params={"around": "first", key: old["block_id"]})
        assert reply.status_code == 409
    invalid = await desk.get(path, params={"around": "first", "limit": 0})
    assert invalid.status_code == 422


@pytest.mark.parametrize("limit", ["1", "25"])
async def test_corrupt_chapter_path(
    store: Store, desk: AsyncClient, limit: str,
) -> None:
    saved = await admit(desk, store, await prepare(desk, pasted("# 章\n\n正文")))
    target = (await read(desk, saved))["blocks"][-1]["block_id"]
    with connect(store.path, write=True) as db:
        db.execute("UPDATE blocks SET parent=NULL WHERE id=?", (target,))
    params = {"around": target, "limit": limit}
    reply = await desk.get(url(saved) + "/blocks", params=params)
    assert reply.status_code == 503


async def test_middle_chunk_returns_to_exact_revision(
    store: Store, desk: AsyncClient, owner: Principal,
) -> None:
    """重复标题和正文跨过多页后，用 C1 片段直接回读 B11 对应的旧版块。"""
    paragraph = "同一段 👩🏽‍💻，检查 e\u0301。" * 120
    section = "## 重名\n\n" + paragraph
    body = "# 根标题\n\n" + "\n\n".join([section] * 63)
    saved = await admit(desk, store, await prepare(desk, pasted(body)))
    manifest = build_manifest(
        store, owner, saved["source_id"], saved["revision_id"],
    )
    offset = len(body[:body.rindex(paragraph)].encode())
    pieces = [p for c in manifest.chunks for p in c.parts if p.start >= offset]
    assert len(pieces) > 1
    assert "".join(p.text for p in pieces).strip() == paragraph
    newer = await prepare(desk, pasted(section))
    await admit(desk, store, newer, saved)
    link = pieces[1]
    page = await read(desk, saved, around=link.block)
    assert not page["current"]
    block, = (b for b in page["blocks"] if b["block_id"] == link.block)
    assert block["position"] > 100
    assert [c["block_id"] for c in page["chapters"]] == list(
        manifest.chunks[-1].headings
    )
    start = block["span"]["start"]
    assert start == offset
    raw = block["text"].encode()
    assert raw[link.start - start:link.end - start].decode() == link.text
