# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""普通照片仅重用上一轮已核验的 PP 读数。目录和文件名均由本轮决定。"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from docrestore.processing.ppvl_evidence import PageEvidence

_READY = ".layout-ready.json"
_HASH = r"^[a-f0-9]{64}$"
_RUN = r"^[a-f0-9]{32}$"


class _Ready(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run: str = Field(pattern=_RUN)
    digest: str = Field(pattern=_HASH)


class _Page(BaseModel):
    source: str
    layout_key: str = Field(pattern=_HASH)
    layout_evidence_sha256: str = Field(pattern=_HASH)
    candidate_sha256: str = Field(pattern=_HASH)


class _Prior(BaseModel):
    mode: str
    guard_layout_v3: bool
    worker: dict[str, Any]
    layout_scope: str
    pages: list[_Page]


@dataclass(frozen=True)
class Plan:
    """控制进程保留授权摘要。工作进程回传命中页名，不授予新内容身份。"""

    digest: str
    worker: dict[str, Any]
    expected: dict[str, str]

    def accepted(self, temp: Path, runtime: dict[str, Any]) -> dict[str, str]:
        names = json.loads((temp / "runtime/hits.json").read_bytes())
        if (not isinstance(names, list) or (names and self.worker != runtime)
                or any(not isinstance(n, str) or n not in self.expected
                       for n in names)):
            raise ValueError("画布复用证据未绑定本轮工作进程")
        return {name: self.expected[name] for name in names}


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def publish(preocr: Path, manifest_digest: str) -> None:
    """仅在本次交付写完后替换一个小指针。中断不影响上一次已核验的运行。"""
    run = preocr.parent
    marker = _Ready(run=run.name, digest=manifest_digest)
    if run.is_symlink() or run.parent.is_symlink() or preocr.is_symlink():
        raise ValueError("画布复用目录异常")
    path = run / ".layout-pending"
    with path.open("xb") as f:
        f.write(marker.model_dump_json().encode())
    path.replace(run.parent / _READY)


def _file(base: Path, *parts: str) -> Path:
    path = base
    for part in parts:
        if part in ("", ".", "..") or Path(part).name != part:
            raise ValueError("画布复用路径异常")
        path /= part
        if path.is_symlink():
            raise ValueError("画布复用路径不得包含符号链接")
    if not path.is_file():
        raise ValueError("画布复用证据不可用")
    return path


def _matches(path: Path, expected: str) -> bool:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest() == expected


def _read(
    root: Path, run: str, page: _Page, name: str, candidate: str,
    source_hash: str, canvas_hash: str,
) -> bytes:
    """即使缓存的页名、画布或主识别候选被换位，也不能借用别页的读数。"""
    if not (
        _matches(_file(root, run, "source", name), source_hash)
        and _matches(
            _file(root, run, "preocr", ".canvas_input", candidate), canvas_hash,
        )
        and _matches(_file(root, run, "preocr", candidate), page.candidate_sha256)
    ):
        raise ValueError("历史画布像素证据不符")
    filename = Path(candidate).with_suffix(".json").name
    raw = _file(root, run, "preocr", ".layout_evidence", filename).read_bytes()
    if (hashlib.sha256(raw).hexdigest() != page.layout_evidence_sha256
            or PageEvidence.model_validate_json(raw).input_sha256 != canvas_hash):
        raise ValueError("历史 PP 证据不符")
    return raw


def version(root: Path) -> str:
    """一册只取一次已提交指针。批次之间其他任务发布新版本不影响当前读取。"""
    if not (root / _READY).exists():
        return "cold"
    try:
        marker = _Ready.model_validate_json(_file(root, _READY).read_bytes())
    except (OSError, ValueError):
        return "invalid_manifest"
    return marker.model_dump_json()


def _load(
    root: Path, scope: str, frozen: str | None = None,
) -> tuple[str, _Prior | None, str]:
    fixed = version(root) if frozen is None else frozen
    if fixed in {"cold", "invalid_manifest"}:
        return "", None, fixed
    try:
        marker = _Ready.model_validate_json(fixed)
        raw = _file(root, marker.run, "preocr", "manifest.json").read_bytes()
        if hashlib.sha256(raw).hexdigest() != marker.digest:
            return "", None, "invalid_manifest"
        prior = _Prior.model_validate_json(raw)
    except (OSError, ValueError):
        return "", None, "invalid_manifest"
    if (prior.layout_scope != scope or prior.mode != "canvas-structure"
            or not prior.guard_layout_v3):
        return "", None, "scope_changed"
    return marker.run, prior, "page_changed"


def stage(
    target: Path, temp: Path, scope: str, entries: list[dict[str, Any]],
    manual: dict[str, tuple[int, int, int, int]], auto: bool,
    *, frozen: str | None = None,
) -> Plan | None:
    """只在本轮临时目录准备候选。是否命中还要由独立 worker 核对当前权重。"""
    root = target.parent.parent
    if root.name != ".ppvl_runs" or not re.fullmatch(_RUN, target.parent.name):
        raise ValueError("仅受管画布任务可复用 PP 证据")
    run, prior, reason = _load(root, scope, frozen)
    by_name = {Path(p.source).name: p for p in prior.pages} if prior else {}
    prepared = {}
    for entry in entries:
        name = Path(entry["source"]).name
        filename = str(entry["candidate"])
        canvas_hash = hashlib.sha256((target / filename).read_bytes()).hexdigest()
        if entry.get("preprocess_image_sha256", canvas_hash) != canvas_hash:
            raise ValueError("核对缓存时画布底图发生变化")
        key = digest([
            name, filename, auto, manual.get(name), entry["source_sha256"],
            canvas_hash, entry["canvas_size"], entry["canvas_to_source"],
            entry["crop_policy"], entry["screen_quad"],
        ])
        entry.update(layout_key=key, layout_cache=reason)
        page = by_name.get(name)
        if page is None or page.layout_key != key:
            continue
        try:
            raw = _read(root, run, page, name, filename,
                        entry["source_sha256"], canvas_hash)
        except (OSError, ValueError):
            entry["layout_cache"] = "invalid_evidence"
            continue
        reuse = temp / "reuse"
        reuse.mkdir(mode=0o700, exist_ok=True)
        (reuse / Path(filename).with_suffix(".json")).write_bytes(raw)
        prepared[filename] = [canvas_hash, page.layout_evidence_sha256]
        entry["layout_cache"] = "runtime_changed"
    if prepared and prior:
        plan = json.dumps({
            "worker": prior.worker, "inputs": prepared,
        }).encode()
        (temp / ".layout-plan").write_bytes(plan)
        return Plan(
            hashlib.sha256(plan).hexdigest(), prior.worker,
            {name: fields[1] for name, fields in prepared.items()},
        )
    return None
