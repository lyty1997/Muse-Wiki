# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""同一组合在独立解释器、同进程正逆序和五线程重叠时，按预标读数和图片字节回读。"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from openpyxl import load_workbook
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pydantic import TypeAdapter

from docrestore.models import MergedDocument, PageOCR
from docrestore.output.exporters.base import export_to_cache
from docrestore.output.exporters.pptx import PptxExporter
from docrestore.output.exporters.xlsx import XlsxExporter
from docrestore.output.markdown_refs import (
    _PARSER, ReadingDocument, iter_page_markers, placed_images,
)
from docrestore.output.renderer import (
    ANCHORED_DOCUMENT_FILENAME, PageReferences, Renderer,
)
from docrestore.pipeline.config import DedupConfig, OutputConfig
from docrestore.pipeline.pipeline import _preserves_document
from docrestore.processing.dedup import IncrementalMerger, PageDeduplicator
from docrestore.processing.table_dedup import table_signature_counts
from scripts.wiki_c0 import figure

from .checks import chunks

_FORWARD = "AB"


def _table(folder: Path, key: str, *, explicit: bool) -> str:
    """父验收历史矩阵。每份文档的表题、行格、可见图和空图占位一起核对。"""
    value = "112.8" if key == "A" else "365.2"
    path = f"images/{key}.png"
    first = f'<img src="{path}" alt="甲">'
    second = '<img src="" alt="乙">'
    third = f'<img src="{path}" alt="勿读">'
    hidden, label, title, tail = "秘密", "读数😀", "后章", "尾"
    end = "12.8 mg"

    def body(close: bool) -> str:
        c = "</caption>" if close else ""
        e = "</td>" if close else ""
        source = (
            f"<table><caption>图例{first}甲{second}{c}<tr><td hidden>{hidden}{third}{e}"
            f"<td>{label}\n\n`</td>` {value}\n\n{e}<td><p>1</p><p>{end}</p>{e}"
            f"</table>\n\n# {title}\n\n{tail}"
        )
        return source if key == "A" else source.replace("\n", "\r\n")

    text, same = body(explicit), body(not explicit)
    raw = text.encode()
    uses = [im for _, im, _ in ReadingDocument(text).images() if im]
    assert [im.visible for im in uses] == [True, True, False]
    assert [im.path for im in uses] == [path, "", path]
    assert [raw[im.start:im.end].decode() for im in uses] == [first, second, third]
    assert table_signature_counts(text) == table_signature_counts(same)
    disabled = text.replace(first, first.replace(path, ""))
    moved = disabled.replace(second, second.replace('""', f'"{path}"'))
    rival = text.split("</table>")[0].replace("图例", "借图").replace(value, "0")
    broken = (
        moved, rival + "</table>\n\n" + disabled, text.replace(end, "0 mg"),
        text.replace(value, "0"), text.replace(" hidden", ""),
    )
    for protected in (False, True):
        for names in (None, [key]):
            assert _preserves_document(text, same, names, protected=protected)
            for wrong in broken:
                assert not _preserves_document(text, wrong, names, protected=protected)
    output = chunks(text)
    assert output.count(value) == 1
    assert hidden not in output
    assert title in output
    assert tail in output

    # 成稿表格保留原始隐藏格。阅读和检索只出现可见值。
    doc = folder / "table.md"
    doc.write_bytes(raw)
    target = folder / "table.xlsx"
    export_to_cache(XlsxExporter(), doc, folder / "images", target)
    workbook = load_workbook(target, read_only=True)
    try:
        sheet, = workbook.worksheets
        row, = sheet.values
        assert row == (hidden, f"{label} `</td>` {value}", f"1 {end}")
    finally:
        workbook.close()
    return sha256(output.encode()).hexdigest()


def _merge(folder: Path, order: str, private: bool | None) -> list[str]:
    source, out = folder / "pages", folder / "out"
    refs = None if private is None else PageReferences(private=private)
    stream = IncrementalMerger(DedupConfig())
    pages: list[PageOCR] = []
    expected: list[tuple[str, str, bytes]] = []
    captions: list[str] = []
    for name in order:
        a = name == "A"
        crop = source / f"{name}_OCR/images/0.png"
        crop.parent.mkdir(parents=True)
        pixels = figure(269, 1 if a else 2)
        crop.write_bytes(pixels)
        title, tail = f"第 {name} 章", f"尾部 {name}"
        expected.append((title, tail, pixels))
        label = "图　例"
        alt = r"1\~2 mg、3\~4 mg" if a else "1~2~~3~4"
        captions.extend(("1~2 mg、3~4 mg" if a else "12~~34", name.lower()))
        cell = f"![*a*][{label}]1~2*3~4*5" if a else f"![~b~][{label}]1*2~3*4~5"
        text = (f"\ufeff[{label}]: images/0.png\n\n# {title}\n\n![{alt}][{label}]"
                f"\n\n|位置|图与值|\n|---|---|\n|{name}|{cell}|\n\n{tail}")
        if not a:
            text = text.replace("\n", "\r\n")
        page = PageOCR(
            Path(f"{name}.png"), (256, 160), text, output_dir=crop.parents[1],
        )
        pages.append(page)
        if refs:
            anchor, key = refs.register(page)
            stream.add_page(page, page_name=anchor, ocr_dirname=key)
        else:
            stream.add_page(page)
    md = stream.get_markdown()
    if refs is None:
        assert md == PageDeduplicator(DedupConfig()).merge_all_pages(pages).markdown
    names = [page.image_path.name for page in pages]
    requests = list(refs.source_names) if refs else names
    assert len(requests) == len(names)
    assert [m[1] for m in iter_page_markers(md, requests)] == requests
    if private:
        assert set(requests).isdisjoint(names)
    _refine(md, set(requests))
    doc, preview = asyncio.run(Renderer(OutputConfig()).render(
        MergedDocument(md), out, ocr_root_dir=source, references=refs,
    ))
    assert [m[1] for m in iter_page_markers(preview, names)] == names
    assert [line for line in preview.splitlines() if line.startswith("<!-- page:")] == [
        f"<!-- page: {name} -->" for name in names
    ]
    assert (out / ANCHORED_DOCUMENT_FILENAME).read_bytes() == preview.encode()
    assert doc == out / "document.md"
    body = doc.read_bytes().decode()
    assert "<!-- page:" not in body
    for content in (body, preview):
        _copies(content, out, expected, captions)
    slides = out / "doc.pptx"
    export_to_cache(PptxExporter(), doc, out / "images", slides)
    return _slides(slides, expected)


def _copies(
    body: str, out: Path, expected: list[tuple[str, str, bytes]], captions: list[str],
) -> None:
    uses = list(placed_images(body, for_reading=True))
    assert [alt for _, _, _, _, alt in uses] == captions
    cursor = 0
    for i, (title, tail, pixels) in enumerate(expected):
        left = body.index(title, cursor) + len(title)
        cursor = body.index(tail, left)
        for _, start, end, path, _ in uses[i * 2:i * 2 + 2]:
            assert start is not None
            assert end is not None
            assert left <= start < end <= cursor
            assert (out / path).read_bytes() == pixels


def _refine(body: str, registered: set[str]) -> None:
    """精修使用归并后的请求页名，检查时尚未恢复原名或复制裁图。"""
    for before, after, same in (
        ("1~2*3~4*5", "12&#42;34&#42;5", "1&#126;23&#126;45"),
        ("1*2~3*4~5", "12&#126;34&#126;5", "1&#42;23&#42;45"),
    ):
        ok, wrong = body.replace(before, same), body.replace(before, after)
        assert table_signature_counts(ok) == table_signature_counts(body)
        assert table_signature_counts(wrong) != table_signature_counts(body)
        for protect in (False, True):
            for names in (None, registered):
                assert _preserves_document(body, ok, names, protected=protect)
                assert not _preserves_document(body, wrong, names, protected=protect)


def _slides(slides: Path, expected: list[tuple[str, str, bytes]]) -> list[str]:
    """全篇图片字节序相同也可能跨页错绑。按输入页同时核对标题、尾行与两次用图。"""
    hashes: list[str] = []
    for slide, (title, tail, pixels) in zip(
        Presentation(str(slides)).slides, expected, strict=True,
    ):
        words = [s.text for s in slide.shapes if s.has_text_frame]
        assert words[0] == title
        assert words[-1].splitlines()[-1] == tail
        pictures = [s.image.blob for s in slide.shapes
                    if s.shape_type == MSO_SHAPE_TYPE.PICTURE]
        assert pictures == [pixels, pixels]
        hashes.extend(sha256(img).hexdigest() for img in pictures)
    return hashes


def _web(key: str) -> None:
    """同一附件在链接内、外各出现一次。只改尾串，后缀显隐和精修结论须一起变化。"""
    visible = key == "A"
    url = "https://lab.org_" + ("&amp;" if visible else "&")
    image = f"![图](images/{key}.png)"
    head = "前<a hidden>备注 "
    text = f"{head}{url} 后文{image}</a>尾{image}"
    doc = ReadingDocument(text)
    end = len(head.encode()) if visible else text.encode().index(b"</a>") + 4
    assert doc.markup()[1] == [(len("前".encode()), end)]
    assert [use.visible for _, use, _ in doc.images() if use] == [visible, True]
    indexed = chunks(text)
    assert "备注" not in indexed
    assert "尾" in indexed
    assert ("后文" in indexed) == visible
    other = text.replace(url, url.removesuffix("amp;") if visible else url + "amp;")
    assert not _preserves_document(text, other, None, protected=False)


def _sample(key: str) -> list[str]:
    assert key in ("A", "B")
    definition = "[ref]: images/a.png"
    assert _PARSER.render(definition) == ""
    _web(key)
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        output = [_table(root, key, explicit=flag) for flag in (True, False)]
        assert output[0] == output[1]
        order = _FORWARD if key == _FORWARD[0] else _FORWARD[::-1]
        results = [
            _merge(root / str(mode), order, mode) for mode in (None, False, True)
        ]
        assert results[0] == results[1] == results[2]
        assert _PARSER.render(definition) == ""
        return output + results[0]


def ordering() -> None:
    controls: dict[str, list[str]] = {}
    for key in _FORWARD:
        result = subprocess.run(  # noqa: S603 — 使用同一解释器与本仓合成样本
            [sys.executable, "-m", "tests.semantics.ordering", key],
            check=True, stdout=subprocess.PIPE, timeout=120,
        )
        controls[key] = TypeAdapter(list[str]).validate_json(result.stdout)
    assert controls["A"][:2] != controls["B"][:2]
    assert controls["A"][2:] == controls["B"][2:][::-1]
    assert len(set(controls["A"][2:])) == 2
    order = _FORWARD + _FORWARD[::-1] + "ABA"
    expected = [controls[k] for k in order]
    assert [_sample(k) for k in order] == expected
    workers = 5
    barrier = Barrier(workers, timeout=30)

    def concurrent(pair: tuple[int, str]) -> list[str]:
        index, key = pair
        if index < workers:
            barrier.wait()
        return _sample(key)

    with ThreadPoolExecutor(workers) as pool:
        assert list(pool.map(concurrent, enumerate(order[::-1]))) == expected[::-1]
    runs = 2 * len(order) * 2
    print("独立进程 A、B，串行", order, "逆序五线程，表格对照", runs,
          "等价接受", runs * 4, "五类破坏拒绝", runs * 4 * 5,
          "另验网址与图位、三种页名配置、磁盘附件和 PPTX、XLSX", flush=True)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("不能关闭验收断言")
    print(json.dumps(_sample(sys.argv[1])))
