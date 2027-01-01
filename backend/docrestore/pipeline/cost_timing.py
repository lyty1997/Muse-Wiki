# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""调度成本使用实际可读回执和单调区间。只输出有限类别的匿名统计。"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from docrestore.pipeline.profiler import StageEvent

Micros = Annotated[int, Field(ge=0, le=7 * 86400 * 1_000_000)]
Amount = Annotated[int, Field(ge=0, le=2**31 - 1)]
Category = Literal[
    "prepare", "io", "verify", "load", "switch", "wait", "handoff", "pressure",
    "pp", "guard", "vl", "llm", "audit", "publish", "warmup", "ocr",
]
_PHASES: dict[str, Category] = {
    "decode": "prepare", "transform": "prepare", "crop": "prepare",
    "candidate": "prepare", "geometry": "prepare", "colors": "prepare",
    "png_write": "io", "png_read": "io", "snapshot": "verify", "weights": "verify",
    "layout_check": "verify", "layout_hit": "verify", "primary_verify": "verify",
    "primary_check": "verify",
    "pp_load": "load", "guard_load": "load", "engine_load": "load",
    "service_setup": "load", "llm_load": "load", "preheat": "warmup",
    "ocr_unload": "switch", "llm_stop": "switch", "engine_shutdown": "switch",
    "ocr_restore": "switch", "handoff": "handoff", "backpressure": "pressure",
    "pp": "pp", "guard": "guard", "primary_predict": "vl", "llm_request": "llm",
    "audit": "audit", "publish_page": "publish", "delivery": "publish", "ocr": "ocr",
}
for _name in ("gpu", "canvas", "lease", "llm", "switch", "model", "owner"):
    _PHASES[f"{_name}_wait"] = "wait"
_MODELS = frozenset({"pp", "guard", "vl", "llm", "ocr"})
_Interval = tuple[int, int]


class Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class Load(Strict):
    """与内容无关的实际工作量，变换为平拍、旋转、透视、手动框等已知类别的计数。"""

    pages: Amount
    books: Amount
    pixels: int = Field(ge=0, le=2**62)
    source_bytes: int = Field(ge=0, le=2**62)
    transforms: tuple[Amount, ...] = Field(max_length=16)
    layout_hits: Amount = 0
    main_hits: Amount = 0
    llm_hits: Amount = 0
    resident: Literal["cold", "ocr", "llm", "both", "warm"]
    mode: Literal["photo", "pdf", "ppt", "code", "mixed"]
    fallback: Literal[
        "none", "memory_low", "memory_unknown", "unmanaged_cpu", "gpu_missing",
        "gpu_hidden", "mixed",
    ] = "none"

    @model_validator(mode="after")
    def check(self) -> Self:
        if (not 0 < self.books <= self.pages
                or max(self.layout_hits, self.main_hits) > self.pages
                or (self.mode == "photo" and (
                    not self.source_bytes or not self.pixels
                    or sum(self.transforms) != self.pages
                ))):
            raise ValueError("工作量或命中数量未核实")
        return self


class Cost(Strict):
    first_us: Micros
    total_us: Micros
    cpu_peak_mib: Amount
    gpu_peak_mib: Amount | None
    pages: Amount
    books: Amount
    phases: dict[Category, Micros]
    calls: dict[Category, Amount]
    overlap_us: Micros
    unknown_us: Micros
    wait_only_us: Micros

    @model_validator(mode="after")
    def check(self) -> Self:
        if (not 0 < self.first_us <= self.total_us or not 0 < self.books <= self.pages
                or not self.cpu_peak_mib or not self.phases
                or self.wait_only_us > self.phases.get("wait", 0)
                or self.wait_only_us >= self.total_us
                or self.overlap_us + self.unknown_us > self.total_us
                or max(self.phases.values()) > self.total_us - self.unknown_us
                or set(self.calls) != _MODELS.intersection(self.phases)
                or any(not n or not self.phases[k] for k, n in self.calls.items())):
            raise ValueError("成本记录无效")
        return self

    def calls_minute(self, phase: Category) -> float | None:
        if phase not in self.calls:
            return None
        return 60_000_000 * self.calls[phase] / self.phases[phase]


@dataclass(frozen=True)
class Delivery:
    """同一观察端核实当前版本可读；准备、预填和轮换单独以区间记。"""

    admitted: float
    first: float
    last: float
    ram_mib: int
    vram_mib: int | None
    verified: bool


def _merged(spans: list[_Interval]) -> list[_Interval]:
    merged: list[_Interval] = []
    for a, b in sorted(spans):
        if not merged or a > merged[-1][1]:
            merged.append((a, b))
        elif b > merged[-1][1]:
            merged[-1] = (merged[-1][0], b)
    return merged


def _covered(spans: list[_Interval], minimum: int = 1) -> int:
    changes: Counter[int] = Counter()
    for a, b in spans:
        changes[a] += 1
        changes[b] -= 1
    total = last = active = 0
    for point, change in sorted(changes.items()):
        if active >= minimum:
            total += point - last
        active += change
        last = point
    return total


def _microseconds(seconds: float) -> int:
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("区间非单调")
    return round(seconds * 1_000_000)


def _phase(event: StageEvent) -> Category | None:
    if not event.name.startswith(("photo.", "schedule.")):
        return None
    key = event.name.partition(".")[2]
    if key.endswith("_unknown") or event.attrs.get("status", "ok") != "ok":
        raise ValueError("存在未核实或未完成的执行")
    kind = _PHASES.get(key)
    if kind in ("pp", "guard", "vl"):
        actual = event.attrs.get("executor")
        if (not isinstance(actual, str) or not re.fullmatch(r"CPU|GPU-[1-9]\d*", actual)
                or actual != event.attrs.get("selected")):
            raise ValueError("模型调用缺少一致的实际设备")
    return kind


_Pages = dict[str, set[int]]
Placement = Mapping[tuple[int, str], bool]


def _pages(
    events: tuple[StageEvent, ...], expected: Placement | None,
) -> dict[int, _Pages]:
    by_book: dict[int, _Pages] = defaultdict(lambda: defaultdict(set))
    for event in events:
        layer = event.name.removeprefix("photo.")
        if layer not in ("pp", "guard", "primary_predict", "layout_hit", "primary_hit"):
            continue
        b, page = event.attrs.get("book"), event.attrs.get("page")
        if type(b) is not int or type(page) is not int or page in by_book[b][layer]:
            raise ValueError("逐页执行凭据重复或缺项")
        by_book[b][layer].add(page)
        if expected is not None and not layer.endswith("_hit"):
            gpu = event.attrs.get("executor") != "CPU"
            if expected.get((b, layer)) != gpu:
                raise ValueError("实际执行设备与可行计划不一致")
    return by_book


def _book(data: _Pages, count: int, layout: int, main: int) -> bool:
    if (type(count) is not int or count <= 0 or layout != len(data["layout_hit"])
            or count != len(data["pp"]) + layout):
        return False
    pages = set(range(1, count + 1))
    return (
        data["pp"] == data["guard"] == pages - data["layout_hit"]
        and data["primary_predict"] == pages - data["primary_hit"]
        and len(data["primary_hit"]) == main
        and data["layout_hit"] <= pages and data["primary_hit"] <= pages
    )


def _fallback(events: tuple[StageEvent, ...]) -> str:
    reasons = set()
    for event in events:
        if event.name == "photo.selection":
            reason = event.attrs["reason"]
            if reason in ("auto_gpu", "explicit_gpu", "profile_cpu", "explicit_cpu"):
                reason = "none"
            reasons.add(reason)
    if not reasons or "unknown" in reasons:
        raise ValueError("缺少前置回退原因")
    return str(next(iter(reasons))) if len(reasons) == 1 else "mixed"


def _photo_check(
    events: tuple[StageEvent, ...], load: Load, calls: Counter[Category],
    expected: Placement | None,
) -> None:
    balances = [e.attrs for e in events if e.name == "photo.balance"]
    if load.mode != "photo" and not balances:
        return
    books = _pages(events, expected)
    audits = [e.attrs["book"] for e in events if e.name == "photo.audit"]
    if (len(balances) != load.books
            or any(b.get("complete") != 1 for b in balances)
            or _fallback(events) != load.fallback
            or sum(b["pages"] for b in balances) != load.pages
            or sum(b["layout_hits"] for b in balances) != load.layout_hits
            or sum(b["primary_hits"] for b in balances) != load.main_hits
            or calls["pp"] != load.pages - load.layout_hits
            or calls["guard"] != calls["pp"]
            or calls["vl"] != load.pages - load.main_hits
            or len(books) != load.books or sorted(books) != sorted(audits)
            or sorted(b["book"] for b in balances) != sorted(books)
            or any(not _book(books[b["book"]], b["pages"], b["layout_hits"],
                             b["primary_hits"]) for b in balances)):
        raise ValueError("照片调用、缓存或复核缺项")


def measure(
    delivery: Delivery, load: Load, events: Iterable[StageEvent],
    *, expected: Placement | None = None,
) -> Cost:
    """成功样本的总成本只取授权读者的墙钟。不同并行关系按实测重叠计算。"""
    if not delivery.verified:
        raise ValueError("交付、执行或质量未核实")
    origin = _microseconds(delivery.admitted)
    total = _microseconds(delivery.last) - origin
    spans: dict[Category, list[_Interval]] = defaultdict(list)
    calls: Counter[Category] = Counter()
    seen: set[tuple[object, ...]] = set()
    records = tuple(events)
    for event in records:
        kind = _phase(event)
        if kind is None:
            continue
        start = _microseconds(event.start_ts) - origin
        stop = _microseconds(event.start_ts + event.duration_s) - origin
        identity = (event.name, event.start_ts, *(event.attrs.get(k) for k in (
            "run", "book", "batch", "page", "attempt",
        )))
        if identity in seen or not 0 <= start <= stop <= total or event.duration_s < 0:
            raise ValueError("区间重复或超出本轮窗口")
        seen.add(identity)
        spans[kind].append((start, stop))
        if kind in _MODELS:
            if start == stop:
                raise ValueError("模型计时缺失")
            calls[kind] += 1
    _photo_check(records, load, calls, expected)
    groups = {k: _merged(span) for k, span in spans.items()}
    all_spans = [s for group in groups.values() for s in group]
    working = [s for k, group in groups.items() if k != "wait" for s in group]
    covered = _covered(all_spans)
    return Cost(
        first_us=_microseconds(delivery.first) - origin, total_us=total,
        cpu_peak_mib=delivery.ram_mib, gpu_peak_mib=delivery.vram_mib,
        pages=load.pages, books=load.books, calls=dict(calls),
        phases={k: sum(b - a for a, b in group) for k, group in groups.items()},
        overlap_us=_covered(all_spans, 2), unknown_us=total - covered,
        wait_only_us=covered - _covered(working),
    )
