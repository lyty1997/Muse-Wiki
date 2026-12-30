# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""临时资料库经工作台路由生成实际响应，交给 Web 页面进行第二侧验收。"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from httpx import AsyncClient

from docrestore.library.contracts import Principal, digest
from docrestore.library.store import Store
from scripts.wiki_c0 import figure
from tests.library.admit_support import Json, admit, read, stage_url, url
from tests.library.conftest import Clock, make_app, make_desk, settings_at
from tests.library.stage_support import assert_unadmitted, prepare
from tests.library.task_support import fixture_task
from tests.library.test_chunks import build, verify

from .oracle import FRONTEND, node

START, INSIDE, END = "开篇😀", "留存", "末页😀"
CELL = "112.8"
TITLE, TAIL = "# 后章", f"尾 {END}"
Span = tuple[int, int]


@dataclass(frozen=True)
class Use:
    name: str
    alt: str
    literal: str


@dataclass(frozen=True)
class Sample:
    key: str
    body: str
    hidden: tuple[str, ...]
    uses: tuple[Use, ...]
    displayed: str
    indexed: str | None = None
    focus: tuple[str, ...] = ()
    approximate: tuple[str, ...] = ()
    original: tuple[tuple[str, str], ...] = ()


def samples() -> list[Sample]:
    first = Use("images/a.png", "图例", '<img alt="图例" src="images/a.png">')
    second = Use("images/b.png", "内", "![内](images/b.png)")
    marked = Use(
        first.name, "1~2、3~4", r"![1\~2、3\~4<!--备注-->][图　例]",
    )
    # 隐藏片段、正文和全部图位在构造输入时分别标注。保留同一行的重复附件。
    other = Use(second.name, "保密", f"<img src={second.name} alt=保密>")
    hidden = f"备注{first.literal}{other.literal}"
    prefix, suffix = "前", INSIDE + first.literal
    plain = prefix + INSIDE
    li = f"<li hidden>备注\n\n{second.literal}{first.literal}\n\n# 备注\n\n"
    td = f"<td hidden>{hidden}"
    literal, value = "</td>", "乙"
    link = "<a hidden>备注\n\n甲 &amp; \\* "
    url, last = "https://localhost", "丙"
    entity = f"{link}{url.replace(':', '&#58;')} {last}{second.literal}</a>"
    next_link = link + "乙www.example.org "
    reference, note = "引用[^n]", "[^n]: 首"
    span = "<span hidden>备注</span>"
    definition = f"[图　例]: {first.name}"
    style = f"<span style='display:/**/none'>{hidden}</span>"
    raw = "正文 &amp; \\* "
    active = f"<strong hidden>备注\n\n# 备注\n\n{second.literal}</strong>"
    # 首次候选的前界不合法。内部标点后重新起始的邮箱结束旧链接，后面的图位可见。
    # 同一附件在旧链接内外各出现一次。反向对照不允许暴露内图或后缀。
    start = f"<a hidden>备注{first.literal}甲 "
    mail = "b@example.org"
    encoded = mail.replace("@", "&#64;")
    inside = f" {last}{second.literal}</a>"
    retry = start + "/a+"
    escaped = start + "&amp; \\*\n/a+"
    no_retry = start + "/a" + mail + inside
    invalid = start + "文a@a._b" + inside
    uses = (first, second, first)
    after = f"{prefix}{mail} {last}{INSIDE}"
    address = "https://lab.org"
    bare = start + address + "_&" + inside
    named = address + "_&amp;"
    # 原文分词把 _ 和实体留给后一个文字节点。整节点可精确回读，内部端点须标近似。
    named_tail = f"_& {last}"
    symbol = "https://🧪.example.org"
    invalid_symbol = start + "https://lab🧪_b.org" + inside
    return [
        Sample("list", f"{prefix}<ul>{li}<li>{suffix}</ul>",
               (li,), (second, first, first), plain),
        Sample("table", f"<table><tr><td>{INSIDE}\n\n`{literal}` {CELL}\n\n"
               f"{td}<td>{value}{first.literal}</table>", (td,), (first, other, first),
               f"{INSIDE}{literal} {CELL}{value}", f"{INSIDE}`{literal}` {CELL}{value}",
               focus=(CELL,), approximate=(INSIDE,)),
        Sample("entity", prefix + entity + suffix, (entity,), (second, first), plain),
        Sample("next", f"{prefix}{next_link}{url} {last}{second.literal}</a>{suffix}",
               (next_link,), (second, first), f"{prefix}{url} {last}{INSIDE}",
               focus=(url, last)),
        Sample("footnote", f"{reference}\n\n{note}\n\n    {span}"
               f"{INSIDE}{marked.literal}\n\n{definition}", (span, definition),
               (marked,), reference + note.replace(" ", "") + INSIDE,
               reference + note + INSIDE),
        Sample("style", f"{raw}{style}<span style='--display:none'>{INSIDE}</span>"
               f"{first.literal}\n\n{marked.literal}\n\n{definition}",
               (style, definition), (first, other, first, marked),
               raw.replace("&amp;", "&").replace("\\*", "*") + INSIDE, raw + INSIDE),
        Sample("active", prefix + active + suffix, (active,), (second, first), plain),
        Sample("mail", prefix + retry + mail + inside + suffix, (retry,), uses,
               after, focus=(mail, last)),
        Sample("encoded", prefix + escaped + encoded + inside + suffix,
               (escaped,), uses, after, after.replace(mail, encoded),
               focus=(mail, mail.split("@")[1], last),
               approximate=(mail.split("@")[1],), original=((mail, encoded),)),
        Sample("boundary", prefix + no_retry + suffix, (no_retry,), uses, plain),
        Sample("domain", prefix + invalid + suffix, (invalid,), uses, plain),
        Sample("bare", prefix + bare + suffix, (bare,), uses, plain),
        Sample("named", prefix + start + named + inside + suffix, (start,), uses,
               after.replace(mail, address + "_&"), after.replace(mail, named),
               focus=(address, named_tail, last), approximate=(last,),
               original=((named_tail, f"_&amp; {last}"),)),
        Sample("symbol", prefix + start + symbol + inside + suffix, (start,), uses,
               after.replace(mail, symbol), focus=(symbol, last)),
        Sample("invalid-symbol", prefix + invalid_symbol + suffix,
               (invalid_symbol,), uses, plain),
    ]


def _locate(data: bytes, parts: tuple[str, ...]) -> list[Span]:
    """按预标的出现次序从原始字节定位，不能搜索最后一个同名图片替代重复图位。"""
    cursor = 0
    spans = []
    for part in parts:
        literal = part.replace("\n", "\r\n").encode()
        start = data.index(literal, cursor)
        cursor = start + len(literal)
        spans.append((start, cursor))
    return spans


def _whole(start: int, end: int, excluded: list[Span]) -> list[Span]:
    """整块选区的独立预期，逐字节扣除隐藏、定义和图片原文。"""
    allowed = bytearray([1]) * (end - start)
    for a, b in excluded:
        left, right = max(a, start), min(b, end)
        if left < right:
            allowed[left - start:right - start] = bytes(right - left)
    matches = re.finditer(b"\x01+", allowed)
    return [(start + m.start(), start + m.end()) for m in matches]


def _anchors(
    block: Json, data: bytes, occurrences: dict[Span, Use], hidden: list[Span],
) -> dict[int, str]:
    span = block["span"]
    start, end = span["start"], span["end"]
    assert data[start:end] == block["text"].encode()
    assert block.get("hidden_ranges", []) == [
        {"start": max(a, start), "end": min(b, end)}
        for a, b in hidden if a < end and start < b
    ]
    placements = [(a, use) for (a, b), use in occurrences.items()
                  if start <= a < b <= end]
    anchors = [a for a in block["anchors"] if a["kind"] == "attachment"]
    ids = {}
    for (at, use), anchor in zip(placements, anchors, strict=True):
        assert anchor["detail"]["name"] == use.name
        assert anchor["span"]["first_line"] == data.count(b"\n", 0, at) + 1
        ids[at] = anchor["anchor_id"]
    assert len(set(ids.values())) == len(ids)
    return ids


async def _asset(
    desk: AsyncClient, preview: Json, use: Use, expected: bytes, base: str, query: str,
) -> tuple[str, str]:
    asset, = [a for a in preview["units"][0]["assets"] if a["name"] == use.name]
    ref = asset["ref"]
    assert ref["sha256"] == digest(expected)
    key: str = ref["id"]
    target = f"{base}/assets/{key}{query}"
    result = await desk.get(target)
    assert result.status_code == 200
    assert result.content == expected
    return key, "/api/v1/" + target


async def _windows(
    desk: AsyncClient, saved: Json, responses: dict[str, Json], blocks: list[Json],
    excluded: list[Span],
) -> list[Json]:
    """顺序读取和正式页面按章节翻页须得到相同的原始块。"""
    windows: list[Json] = []
    collected: list[Json] = []
    cursor = "first"
    while cursor:
        route = f"/api/v1/{url(saved)}/blocks?around={cursor}"
        assert route not in responses
        page = responses[route] = await read(desk, saved, around=cursor)
        raw = [b["text"] for b in page["blocks"]]
        collected.extend(page["blocks"])
        windows.append({
            "raw": raw, "first": page["blocks"][0]["block_id"],
            "titles": [c["title"] for c in page["chapters"]],
            "whole": [_whole(b["span"]["start"], b["span"]["end"], excluded)
                      for b in page["blocks"]],
        })
        cursor = page["next_block_id"]
    assert collected == blocks
    return windows


async def _capture(
    desk: AsyncClient, item: Sample, store: Store, owner: Principal,
    stage: Json, text: str, images: dict[str, bytes],
) -> Json:
    unit, = stage["units"]
    assert unit["text"] == text
    data = text.encode()
    hidden = _locate(data, item.hidden)
    assert unit["hidden_ranges"] == [{"start": a, "end": b} for a, b in hidden]
    positions = _locate(data, tuple(u.literal for u in item.uses))
    occurrences = dict(zip(positions, item.uses, strict=True))
    visible = {p: use for p, use in occurrences.items()
               if not any(a <= p[0] < p[1] <= b for a, b in hidden)}
    excluded = hidden + positions
    paths: list[str] = []
    for (pos, use), occurrence in zip(visible.items(), unit["image_alts"], strict=True):
        key, path = await _asset(
            desk, stage, use, images[use.name], stage_url(stage), "",
        )
        paths.append(path)
        assert occurrence["asset_id"] == key
        assert occurrence["alt"] == use.alt
        assert (occurrence["start"], occurrence["end"]) == pos

    saved = await admit(desk, store, stage)
    page = await read(desk, saved)
    blocks = page["blocks"]
    anchors: dict[int, str] = {}
    for block in blocks:
        anchors.update(_anchors(block, data, occurrences, hidden))
    assert list(anchors) == [a for a, _ in positions]
    manifest = build(store, owner, saved)
    await verify(desk, saved, manifest)
    body = "".join(c.text for c in manifest.chunks)
    # C1 保留转义与实体，普通阅读显示解码文字。只忽略块间换行。
    expected = START + (item.indexed or item.displayed) + TITLE + TAIL
    assert body.replace("\r", "").replace("\n", "") == expected
    for chunk in manifest.chunks:
        for part in (*chunk.context, *chunk.parts):
            assert not any(a < part.end and part.start < b for a, b in excluded)
    nodes = [(b, node) for b in blocks for node in b.get("image_nodes", [])]
    fixed: list[str] = []
    for use, view, (block, anchor), image in zip(
        visible.values(), unit["image_alts"], nodes, manifest.figures, strict=True,
    ):
        key, path = await _asset(
            desk, page, use, images[use.name], url(saved), "?role=attachment",
        )
        fixed.append(path)
        assert anchor["anchor_id"] == anchors[view["start"]]
        span = block["span"]
        assert span["start"] <= view["start"] < view["end"] <= span["end"]
        assert image.unit == block["unit_id"]
        assert image.block == block["block_id"]
        assert image.reason is None
        assert image.attachment == key
        assert image.caption == anchor["alt"] == view["alt"]
        assert image.start == anchor["start"] == view["start"]
        assert image.end == anchor["end"] == view["end"]
    library = f"libraries/{store.id}"
    responses = {"/api/v1/" + stage_url(stage): stage}
    windows = await _windows(desk, saved, responses, blocks, excluded)
    assert [name for window in windows for name in window["titles"]] == [TITLE]
    for resource in (
        library + "/entries", library + "/removals", "sources/" + saved["source_id"],
    ):
        response = await desk.get(resource)
        assert response.status_code == 200
        responses["/api/v1/" + resource] = response.json()
    return {
        "key": item.key, "library": store.id, "stage": stage["stage_id"],
        "target": {k: saved[k] for k in ("source_id", "revision_id")},
        "source": text, "responses": responses, "windows": windows,
        "stagePaths": paths, "fixedPaths": fixed,
        "stageWhole": _whole(0, len(data), excluded),
        "terms": [START, INSIDE, END, *item.focus], "approximate": item.approximate,
        "original": dict(item.original),
        "displayed": START + item.displayed + TITLE[2:] + TAIL,
        "images": [
            {"alt": use.alt,
             "bytes": base64.b64encode(images[use.name]).decode("ascii")}
            for use in visible.values()
        ],
    }


async def capture(root: Path, item: Sample) -> Json:
    root.mkdir()
    store = Store(settings_at(root), clock=Clock())
    store.open()
    try:
        owner = Principal(store.id, "owner")
        app = make_app(store, owner)
        task = fixture_task(root)
        app.state.task_manager = task.manager
        images = {f"images/{k}.png": figure(269, i) for i, k in enumerate("ab", 1)}
        for name, raw in images.items():
            (task.sample.result.parent / name).write_bytes(raw)
        source = f"\ufeff{START}\n\n{item.body}\n\n{TITLE}\n\n{TAIL}"
        text = source.replace("\n", "\r\n")
        update = task.manager.update_result_markdown
        assert await update(task.task.task_id, 0, text) is None
        async with make_desk(app) as desk:
            stage = await prepare(desk, task.request().model_dump())
            assert_unadmitted(store)
            return await _capture(desk, item, store, owner, stage, text, images)
    finally:
        store.close()


async def _responses(root: Path) -> list[Json]:
    return [await capture(root / item.key, item) for item in samples()]


def reader() -> None:
    with TemporaryDirectory() as folder:
        root = Path(folder)
        rows = asyncio.run(_responses(root))
        path = root / "reader.json"
        path.write_text(json.dumps(rows), encoding="utf-8")
        result = root / "results.json"
        subprocess.run(  # noqa: S603 — 仅运行锁定的本地测试，输入来自当次合成任务
            [node(), "node_modules/vitest/vitest.mjs", "run", "--config",
             "tests/semantics/vitest.config.ts",
             "--reporter=default", "--reporter=json",
             "--outputFile.json=" + str(result)],
            env={**os.environ, "SEMANTIC_SAMPLES": str(path)}, cwd=FRONTEND,
            timeout=180, check=True,
        )
        report = json.loads(result.read_bytes())
        assert rows
        assert report["numPassedTests"] == report["numTotalTests"] == 2 * len(rows)
        print("临时库文档", len(rows), "Web 读取", report["numPassedTests"],
              "预期可见请求", sum(2 * len(row["images"]) for row in rows))
