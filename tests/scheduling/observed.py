# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""根据当轮工作进程、来源与交付三方回执生成 298.1 工作量，另验硬件窗口。"""

from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from docrestore.pipeline.profiler import StageEvent
from tests.recovery.check_photos import verify_page_files

from .device_samples import durations
from .protocol import Delivery, Work
from .reader import Read


@dataclass(frozen=True)
class Review:
    """调用方须另行核对文本真值、控制权、执行权限及设备进程归属。"""

    quality: bool
    authorized: bool
    released: bool
    binding: bool
    refinement: bool


def _end(event: StageEvent) -> float:
    return event.start_ts + event.duration_s


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _evidence(
    output: Path, source: Path, names: list[str], hits: list[int],
    previous: frozenset[Path],
) -> list[int]:
    run = output / ".ppvl_runs"
    pointer = json.loads((run / ".layout-ready.json").read_bytes())
    current = run / pointer["run"]
    assert current.resolve().parent == run.resolve()
    assert current.resolve() not in previous
    proof = json.loads((current / "review" / "核验报告.json").read_bytes())
    manifest = current / "preocr" / "manifest.json"
    assert pointer["digest"] == _digest(manifest)
    assert proof["pp_manifest_sha256"] == pointer["digest"]
    assert proof["final_sha256"] == _digest(output / "document.md")
    header = json.loads(manifest.read_bytes())
    assert header["guard_layout_v3"]
    prepared = header["pages"]
    assert len(set(names)) == len(names)
    assert [Path(p["source"]).name for p in prepared] == names
    assert [i for i, page in enumerate(prepared, 1)
            if page.get("layout_cache") == "hit"] == hits
    audited = []
    for i, (name, page) in enumerate(zip(names, proof["pages"], strict=True), 1):
        assert page["page"] == name
        verify_page_files(source / name, output, current, prepared[i - 1], page)
        assert page["status"] in ("no_detected_issue", "review_required")
        audited.append(i)
    return audited


class Observed:
    """不以日志中的累计数、策略名称或进度推测执行器、缓存或成稿就绪。"""

    def __init__(self, output: Path, read: Read) -> None:
        self.read = read
        self.output = output
        self.by: dict[str, list[StageEvent]] = defaultdict(list)
        self.segments: list[StageEvent] = []
        for raw in json.loads((output / "profile.json").read_bytes()):
            event = StageEvent(**raw)
            if event.name == "llm.refine_one":
                self.segments.append(event)
            if not event.name.startswith("photo."):
                continue
            assert math.isfinite(event.duration_s)
            assert event.duration_s >= 0
            assert read.accepted <= event.start_ts <= _end(event) <= read.terminal
            self.by[event.name[6:]].append(event)
        identity = {(e.attrs["run"], e.attrs["book"])
                    for group in self.by.values() for e in group}
        assert len(identity) == 1
        for group in self.by.values():
            group.sort(key=lambda e: e.start_ts)

    def one(self, stage: str) -> StageEvent:
        row, = self.by[stage]
        assert row.attrs["status"] == "ok"
        return row

    def pages(self, stage: str) -> list[int]:
        # 部分命中和并发时顺序由真正的提交、核验与页标保证。
        return sorted(e.attrs["page"] for e in self.by[stage])

    def _batches(self, pages: int) -> tuple[list[int], float, float]:
        """首批须已通过交接。多批取生产者就绪时刻，排除末批等待消费的时间。"""
        widths: list[int] = []
        start = 1
        handed = self.by["handoff"]
        prepared = self.by["preprocess"]
        assert handed
        for work, transfer in zip(prepared, handed, strict=True):
            assert _end(work) <= transfer.start_ts
            assert work.attrs["status"] == transfer.attrs["status"] == "ok"
            assert work.attrs.get("first", 1) == transfer.attrs.get("first", 1) == start
            width = transfer.attrs.get("pages", pages)
            assert width == work.attrs.get("pages", pages)
            widths.append(width)
            start += width
        assert start == pages + 1
        first = _end(handed[0])
        last = _end(prepared[-1]) if len(handed) > 1 else first
        return widths, first, last

    def waiting(self) -> float:
        intervals = [
            (e.start_ts, _end(e)) for name, events in self.by.items()
            if name.endswith("_wait") and name != "handoff_wait" for e in events
        ]
        return durations((self.read.accepted, self.read.last), intervals).covered

    def devices(self) -> tuple[
        Literal["gpu", "cpu"], Literal["gpu", "cpu", "none"], Literal["gpu", "none"],
    ]:
        selected, = {e.attrs["selected"] for e in self.by["selection"]}
        assert selected == "CPU" or selected == "cpu" or selected.startswith("GPU-")
        cpu = selected.lower() == "cpu"
        for layer in ("pp", "guard", "primary_predict"):
            for event in self.by[layer]:
                a = event.attrs
                assert a["status"] == "ok"
                assert a["worker"] > 0
                assert a["selected"] == a["executor"]
                if layer == "primary_predict":
                    assert a["executor"].startswith("GPU-")
                else:
                    assert a["executor"] == selected
        if self.by["primary_predict"]:
            return ("cpu", "cpu", "gpu") if cpu else ("gpu", "gpu", "gpu")
        return "cpu" if cpu else "gpu", "none", "none"

    def delivery(
        self, work: Work, origin: float, review: Review, *, index: int = 0,
    ) -> Delivery:
        read = self.read
        item = read.result[index]
        assert origin <= read.accepted <= read.terminal <= read.first <= read.last
        assert item.task_id == read.task.task_id
        assert item.output_path == str(self.output / "document.md")
        assert read.task.trace.terminal == "completed"
        assert read.task.trace.exit == "returned"
        assert item.page_names
        source = Path(read.task.image_dir) / item.doc_dir
        evidence = _evidence(
            self.output, source, item.page_names, self.pages("layout_hit"),
            read.previous,
        )
        assert item.markdown == (self.output / ".document.anchored.md").read_text(
            encoding="utf-8",
        )
        bal = self.one("balance").attrs
        assert bal["complete"] == 1
        assert not bal["unconfirmed"]
        assert not bal["retried"]
        assert self.pages("primary_request") == self.pages("primary_predict")
        batches, first, last = self._batches(work.pages)
        returned = self.one("book_return")
        assert _end(self.one("audit")) <= returned.start_ts <= read.terminal
        vl = self.by["primary_predict"]
        pages = self.by["publish_page"]
        assert [e.attrs["page"] for e in pages] == list(range(1, work.pages + 1))
        internal = self.segments if work.refine else pages
        assert internal
        assert all(read.accepted <= event.start_ts <= _end(event) <= returned.start_ts
                   for event in internal)
        selected, actual, primary = self.devices()

        def ms(t: float) -> int:
            return round((t - origin) * 1000)

        result = Delivery(
            name=work.name, accepted=ms(read.accepted),
            wait=round(self.waiting() * 1000),
            first_call=ms(vl[0].start_ts) if vl else None,
            internal=ms(min(map(_end, internal))), verified=ms(returned.start_ts),
            first_read=ms(read.first), last_read=ms(read.last),
            pp=self.pages("pp"), guard=self.pages("guard"),
            vl=self.pages("primary_predict"), pp_hits=self.pages("layout_hit"),
            vl_hits=self.pages("primary_hit"), audited=evidence,
            delivered=[e.attrs["page"] for e in pages],
            bound=review.binding, current=True, quality=review.quality,
            authorized=review.authorized, released=review.released, cancelled=False,
            refinement_checked=review.refinement,
            refine_calls=len(self.by["llm_request"]),
            segment_hits=len(self.by["segment_hit"]),
            final_hits=len(self.by["final_hit"]),
            batches=batches, handoff=ms(first), last_prepared=ms(last),
            selected=selected, actual=actual, primary=primary,
        )
        result.validate_work(work)
        return result
