# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""模拟识别与真实识别后的显式修订共用同一份图位、图注及原文字节预期。"""

from __future__ import annotations

from dataclasses import dataclass

from httpx import AsyncClient

from docrestore.library.chunks import Manifest
from docrestore.library.contracts import digest
from docrestore.pipeline.pipeline import _preserves_document

from .admit_support import Json, read, url

CAPTION = "1~2 mg、3~4 mg"
USE = r"![1\~2 mg、3\~4 mg][x]"
UNESCAPED = f"![{CAPTION}][x]"
_NOTE, _LEAK, _ALT = "隐藏备注", "泄漏", "隐图"
HIDDEN = f"<li hidden>{_NOTE}\n\n{_LEAK}![{_ALT}][y]\n\n"
CELL = "<td hidden>隐藏"
_LEAD, _ITEM = "前", "可见😀尾"
_COLUMNS, _ROW = ("读数", "标签"), "甲"


@dataclass(frozen=True)
class Passage:
    """在构造输入时划分预期隐藏区和可见原文。图位与后续定义不变。"""

    hidden: str = ""
    visible: str = ""
    closing: str = ""
    change: tuple[str, str] = (USE, UNESCAPED)

    @property
    def markdown(self) -> str:
        cell = self.hidden + self.visible + USE + self.closing
        return (
            f"{_LEAD}<ul>{HIDDEN}<li>{_ITEM}</li></ul>\n\n"
            f"|{'|'.join(_COLUMNS)}|\n|---|---|\n|{_ROW}|{cell}|"
        )


_START = "<a hidden>秘密甲 /a"
_MAIL = "b@example.org"
_RETRY = _START + "+"
_REMOVE = (_RETRY, _START)
_WEB_START = "<a hidden>秘密甲 "
_BARE = "https://lab.org_&"
_NAMED = _BARE + "amp;"
PASSAGES = {
    "mixed": Passage(),
    "mail": Passage(_RETRY, _MAIL + " 丙", "</a>", _REMOVE),
    "encoded": Passage(_RETRY, _MAIL.replace("@", "&#64;") + " 丙", "</a>", _REMOVE),
    "guarded": Passage(_START + _MAIL + " 密</a>", " 丙", "", (_START, _RETRY)),
    # 两种写法解码后相同。原始尾串决定后文与图片是否仍在隐藏链接内。
    "web-visible": Passage(_WEB_START, _NAMED + " 丙", "</a>", (_NAMED, _BARE)),
    "web-hidden": Passage(
        _WEB_START + _BARE + " 密</a>", " 丙", "", (_BARE, _NAMED),
    ),
}


def check_refinement(text: str, passage: Passage) -> None:
    """单项消融，错误读数须拒绝，不能因包含隐藏段落就一律拒绝改写。"""
    assert text.count(USE) == 1
    assert text.count(HIDDEN) == 1
    equivalent = USE.replace(r"\~", "&#126;")
    changes = {
        (USE, UNESCAPED): False, (USE, equivalent): True,
        (HIDDEN, HIDDEN + "</li>"): True, passage.change: False,
    }
    for protected in (True, False):
        for (old, new), accept in changes.items():
            assert text.count(old) == 1
            changed = text.replace(old, new)
            result = _preserves_document(text, changed, None, protected=protected)
            assert result is accept


def _expected(data: bytes, passage: Passage) -> tuple[list[tuple[int, int]], str]:
    """从交付的原文定位预标片段。行中 [x] 示例不能代替单独一行的定义。"""
    assert data.count(passage.markdown.encode()) == 1
    hidden = []
    literals = [CELL, HIDDEN] if CELL.encode() in data else [HIDDEN]
    if passage.hidden:
        literals.append(passage.hidden)
    for literal in literals:
        assert data.count(literal.encode()) == 1
        start = data.index(literal.encode())
        hidden.append((start, start + len(literal.encode())))
    names = []
    for label in ("y", "x"):
        prefix = f"[{label}]: ".encode()
        start = data.index(b"\n" + prefix) + 1
        line = data[start:].splitlines()[0]
        name = line[len(prefix):].decode()
        assert name.startswith("images/")
        names.append(name)
        hidden.append((start, start + len(line)))
    return hidden, names[-1]


def _asset(unit: Json, name: str, crop: bytes) -> str:
    asset, = [a for a in unit["assets"] if a["name"] == name]
    ref = asset["ref"]
    assert ref["role"] == "attachment"
    assert ref["sha256"] == digest(crop)
    key: str = ref["id"]
    return key


async def check_append(desk: AsyncClient, first: Json, second: Json) -> None:
    """核对两次录入后的实际来源和父子关系，避免另建来源也能按两个版本读回。"""
    assert second["source_id"] == first["source_id"]
    assert second["revision_id"] != first["revision_id"]
    response = await desk.get("sources/" + first["source_id"])
    assert response.status_code == 200
    info = response.json()
    assert info["source_id"] == first["source_id"]
    assert info["current_revision_id"] == second["revision_id"]
    assert [(v["revision_id"], v["parent"]) for v in info["revisions"]] == [
        (second["revision_id"], first["revision_id"]), (first["revision_id"], None),
    ]


async def check_mixed_preview(
    desk: AsyncClient, stage: Json, crop: bytes, raw: bytes, passage: Passage,
) -> None:
    unit, = stage["units"]
    assert raw == unit["text"].encode()
    hidden, name = _expected(raw, passage)
    assert unit["hidden_ranges"] == [{"start": a, "end": b} for a, b in hidden]
    node, = unit["image_alts"]
    assert node["asset_id"] == _asset(unit, name, crop)
    assert node["alt"] == CAPTION
    assert raw[node["start"]:node["end"]].decode() == USE
    preview = await desk.get(
        f"staged-documents/{stage['stage_id']}/assets/{node['asset_id']}",
    )
    assert preview.status_code == 200
    assert preview.content == crop


async def check_mixed_reading(
    desk: AsyncClient, saved: Json, manifest: Manifest, crop: bytes, raw: bytes,
    passage: Passage,
) -> None:
    page = await read(desk, saved)
    unit, = page["units"]
    hidden, name = _expected(raw, passage)
    for part in page["blocks"]:
        begin, end = part["span"]["start"], part["span"]["end"]
        assert raw[begin:end] == part["text"].encode()
        assert part.get("hidden_ranges", []) == [
            {"start": max(a, begin), "end": min(b, end)}
            for a, b in hidden if a < end and begin < b
        ]
    block, = [b for b in page["blocks"] if b.get("image_nodes")]
    node, = block["image_nodes"]
    anchor, = [a for a in block["anchors"] if a["anchor_id"] == node["anchor_id"]]
    assert anchor["kind"] == "attachment"
    assert anchor["detail"]["name"] == name
    span = anchor["span"]
    assert span["start"] <= node["start"] < node["end"] <= span["end"]
    image, = manifest.figures
    assert image.unit == block["unit_id"] == unit["unit_id"]
    assert image.block == block["block_id"]
    assert image.reason is None
    assert image.attachment == _asset(unit, name, crop)
    assert image.caption == node["alt"] == CAPTION
    assert image.start is not None
    assert image.start == node["start"]
    assert image.end is not None
    assert image.end == node["end"]
    assert raw[image.start:image.end].decode() == USE
    for chunk in manifest.chunks:
        for item in (*chunk.context, *chunk.parts):
            assert not any(a < item.end and item.start < b for a, b in hidden)
    text = "".join(chunk.text for chunk in manifest.chunks)
    visible = _LEAD + _ITEM + "".join(_COLUMNS) + _ROW + passage.visible
    assert visible in text.replace("\n", "")
    assert not any(value in text for value in (_NOTE, _LEAK, _ALT, "[y]:"))
    if _MAIL in passage.hidden:
        assert _MAIL not in text
    if _BARE in passage.hidden:
        assert _BARE not in text
    attachment = await desk.get(
        f"{url(saved)}/assets/{image.attachment}", params={"role": "attachment"},
    )
    assert attachment.status_code == 200
    assert attachment.content == crop
