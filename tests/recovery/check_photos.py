# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""独立回读合成照片的冷暖运行。仅接受同一输入及同一配置下未改写的交付目录。"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops

from .photos import COUNTS, readings

_NAMES = ["page1.JPG", "page2.JPG"]


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_page_files(
    source: Path, directory: Path, run: Path,
    entry: dict[str, Any], audit: dict[str, Any],
) -> tuple[Path, Path]:
    """逐文件复算来源、画布、布局、裁片、识别与坐标凭据，像素真值由样本另验。"""
    page = source.name
    assert Path(entry["source"]).name == page
    original = _digest(source)
    assert _digest(run / "source" / page) == original
    root = run / "preocr"
    stem = source.stem
    result = directory / f"{stem}_OCR"
    canvas = root / ".canvas_input" / f"{stem}.png"
    layout = root / ".layout_evidence" / f"{stem}.json"
    candidate = root / f"{stem}.png"
    assert audit["source_sha256"] == entry["source_sha256"] == original
    assert audit["canvas_sha256"] == entry["preprocess_image_sha256"] == _digest(canvas)
    assert audit["pp_evidence_sha256"] == entry["layout_evidence_sha256"]
    assert audit["pp_evidence_sha256"] == _digest(layout)
    assert audit["vl_input_sha256"] == entry["candidate_sha256"] == _digest(candidate)
    assert audit["vl_result_sha256"] == _digest(result / "result.mmd")
    assert json.loads(layout.read_bytes())["input_sha256"] == audit["canvas_sha256"]
    coords = json.loads((result / "coordinates.json").read_bytes())
    assert coords["input_sha256"] == audit["vl_input_sha256"]
    assert coords["result_sha256"] == audit["vl_result_sha256"]
    with Image.open(candidate) as ocr:
        assert coords["image_size"] == list(ocr.size)
    assert audit["crop_box"] == entry["content_box"]
    return canvas, candidate


def _page(
    source: Path, directory: Path, run: Path,
    entry: dict[str, Any], audit: dict[str, Any],
) -> list[object]:
    canvas, candidate = verify_page_files(source, directory, run, entry, audit)
    assert audit["crop_box"] is None
    assert entry["content_box"] is None
    # 独立于 OpenCV 的像素预期。这两页没有屏幕边界和侧栏。
    with (
        Image.open(source) as raw, Image.open(canvas) as full,
        Image.open(candidate) as ocr,
    ):
        assert full.size == ocr.size == raw.size == (3488, 2624)
        assert ImageChops.difference(full, raw).getbbox() is None
        assert ImageChops.difference(ocr, raw).getbbox() is None
    return [
        audit["canvas_sha256"], audit["vl_result_sha256"],
        audit["status"], audit["issue_counts"], entry["decision_reason"],
    ]


def check_values(text: str) -> None:
    """合成表没有正文标记。去掉表格标签和空格后逐行比较，不忽略标点、单位或顺序。"""
    actual = re.sub(r"</?(?:table|tbody|tr|td)\b[^>]*>|\s", "", text)
    expected = [
        "".join(line.split())
        for page, count in enumerate(COUNTS, 1)
        for line in readings(page, count)
    ]
    assert actual.count("记录编号") == len(expected)
    cursor = 0
    for line in expected:
        position = actual.find(line, cursor)
        assert position >= cursor
        cursor = position + len(line)


def verify(source: Path, directory: Path, *, runs: int = 2) -> dict[str, object]:
    check_values((directory / "document.md").read_text(encoding="utf-8"))
    final = _digest(directory / "document.md")
    observed: list[list[object]] = []
    digests: set[tuple[str, ...]] = set()
    for path in sorted((directory / ".ppvl_runs").glob("*/review/核验报告.json")):
        run = path.parent.parent
        audit = json.loads(path.read_bytes())
        manifest = run / "preocr" / "manifest.json"
        assert audit["pp_manifest_sha256"] == _digest(manifest)
        assert audit["final_sha256"] == final
        assert [p["page"] for p in audit["pages"]] == _NAMES
        items = json.loads(manifest.read_bytes())["pages"]
        pages = [
            _page(source / name, directory, run, entry, page)
            for name, entry, page in zip(_NAMES, items, audit["pages"], strict=True)
        ]
        observed.append([pages, audit["status"], audit["summary"]])
        digests.add(tuple(p["pp_evidence_sha256"] for p in audit["pages"]))
    assert len(observed) == runs
    assert len(digests) == 1
    assert all(run_result == observed[0] for run_result in observed)
    return {"runs": runs, "final": final, "result": observed[0]}


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("必须开启断言")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--runs", type=int, default=2)
    options = parser.parse_args()
    print(json.dumps(verify(options.source, options.output, runs=options.runs)))
