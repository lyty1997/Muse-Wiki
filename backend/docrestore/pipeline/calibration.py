# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""有限的工作流样本和只读估计。只接受持有者核验过的匿名执行身份。"""

from __future__ import annotations

import hashlib
import json
import math
import os
import statistics
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from itertools import pairwise
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Literal, Self

from pydantic import Field, ValidationError, model_validator

from docrestore.pipeline.cost_timing import (
    Cost, Delivery, Load, Placement, Strict, measure,
)
from docrestore.pipeline.profiler import MemoryProfiler
from docrestore.pipeline.resources import Owner, Plan, Snapshot, Stage

_FORMAT = "K1"
_MAX_BYTES = 2 * 1024**2
_TTL_S = 30 * 86400
_CAPACITY = 512
_LIMIT = 24
# 与 B 的独立合成原组核对。此处不接受用户文件哈希。
CALIBRATION_GROUP = "72cea74d875fded500026476f012cb5aafde63f3258355a9db244545ae3d8b11"
Digest = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]
Origin = Literal["passive", "synthetic"]
Outcome = Literal["ok", "failed", "cancelled", "missing", "interrupted"]


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Machine:
    hardware: str
    driver: str
    versions: str
    algorithm: str


@dataclass(frozen=True)
class Profile:
    key: str
    load: Load
    gpu: bool
    placement: Placement


def profile(
    hardware: Snapshot, plan: Plan, environment: Machine, load: Load,
) -> Profile:
    """只用于 H 的可行输出。执行顺序和同组并发保留，瞬时值和内部任务 ID 排除。"""
    if (not all(asdict(environment).values()) or not hardware.cores
            or not plan.groups or not all(plan.groups)):
        raise ValueError("缺少成本环境")
    actions = []
    devices: set[int] = set()
    placement = {}
    layers = {
        Stage.LAYOUT: "pp", Stage.GUARD: "guard", Stage.PRIMARY: "primary_predict",
    }
    tasks = {k: i for i, k in enumerate(sorted(
        {s.request.task for g in plan.groups for s in g},
    ))}
    for group in plan.groups:
        steps = []
        for step in group:
            r, proof = step.request, step.binding
            if (not r.authorized or proof is None or not proof.ready
                    or proof.actual != r.target or proof.owner != r.owner
                    or proof.generation != r.generation or proof.epoch != hardware.epoch
                    or r.target.devices is None):
                raise ValueError("缺少本次实际执行身份")
            devices.update(r.target.devices)
            if r.stage in layers:
                placement[tasks[r.task] + 1, layers[r.stage]] = bool(r.target.devices)
            steps.append((
                tasks[r.task], r.stage, r.owner, asdict(r.target), r.concurrent,
                r.pixels, proof.mask, proof.logical, proof.locations,
                proof.independent if r.owner == Owner.REMOTE else None,
            ))
        actions.append(sorted(steps, key=lambda s: (s[0], s[1])))
    topology = sorted((c.index, c.pci, c.total_mib) for c in hardware.cards)
    context = (
        _FORMAT, asdict(environment), hardware.cores, hardware.allowed, topology,
        plan.batch, actions, load.model_dump(),
    )
    return Profile(_digest(context), load, bool(devices), MappingProxyType(placement))


class Receipt(Strict):
    event: str = Field(pattern="^[a-f0-9]{32}$")
    key: Digest
    at: int = Field(ge=0, le=2**40)
    origin: Origin
    outcome: Outcome
    cost: Cost | None

    @model_validator(mode="after")
    def check(self) -> Self:
        if (self.outcome == "ok") != (self.cost is not None):
            raise ValueError("失败样本不得参与成本")
        return self


class _File(Strict):
    version: Literal["K1"]
    rows: tuple[Receipt, ...] = Field(max_length=_CAPACITY)
    checksum: Digest

    @model_validator(mode="after")
    def check(self) -> Self:
        if (self.checksum != _checksum(self.rows)
                or len({r.event for r in self.rows}) != len(self.rows)
                or any(a.at > b.at for a, b in pairwise(self.rows))):
            raise ValueError("成本文件损坏、重复或时序无效")
        return self


def _checksum(rows: tuple[Receipt, ...]) -> str:
    return _digest([r.model_dump() for r in rows])


@dataclass(frozen=True)
class Estimate:
    samples: int
    begin_s: int
    end_s: int
    first_us: float
    first_tail_us: int
    total_us: float
    total_tail_us: int
    wait_tail_us: int
    pages_min: float
    books_hour: float
    ram_mib: int
    vram_mib: int | None
    noisy: bool


@dataclass(frozen=True)
class Result:
    status: Literal["unknown", "expired", "failed", "partial", "noisy", "ready"]
    samples: int
    errors: int
    estimate: Estimate | None = None


@dataclass(frozen=True)
class Frozen:
    version: str
    results: Mapping[str, Result]

    def lookup(self, profile: Profile) -> Result:
        return self.results.get(profile.key, Result("unknown", 0, 0))


def _tail(values: list[int]) -> int:
    return sorted(values)[math.ceil(len(values) * 0.95) - 1]


def _estimate(group: list[Receipt]) -> Estimate:
    costs = [r.cost for r in group if r.cost is not None]
    first = [c.first_us for c in costs]
    wall = [c.total_us for c in costs]
    ram = [c.cpu_peak_mib for c in costs]
    vram = [c.gpu_peak_mib for c in costs if c.gpu_peak_mib is not None]
    median = statistics.median
    return Estimate(
        len(costs), group[0].at, group[-1].at, median(first), _tail(first),
        median(wall), _tail(wall), _tail([c.phases.get("wait", 0) for c in costs]),
        median([c.pages * 60_000_000 / c.total_us for c in costs]),
        median([c.books * 3_600_000_000 / c.total_us for c in costs]),
        max(ram), max(vram) if len(vram) == len(ram) else None,
        any(_tail(s) > 1.5 * median(s) for s in (first, wall)),
    )


def _drift(values: list[int]) -> bool:
    if len(values) < 6:
        return False
    base = statistics.median(values[-6:-3])
    return (min(values[-3:]) > base * 1.25 or max(values[-3:]) < base * 0.75)


def _evaluate(rows: list[Receipt], now: int) -> Result:
    if any(row.at > now for row in rows):
        return Result("expired", 0, 0)
    valid: dict[Origin, list[Receipt]] = {"synthetic": [], "passive": []}
    errors = 0
    state: Literal["unknown", "expired", "failed", "partial"] = "unknown"
    for row in rows:
        if not 0 <= now - row.at < _TTL_S:
            state = "expired"
            continue
        if not row.cost:
            errors += 1
            if row.outcome not in {"interrupted", "cancelled"}:
                state = "failed"
                valid = {"synthetic": [], "passive": []}
            continue
        lane = valid[row.origin]
        lane.append(row)
        if _drift([r.cost.total_us - r.cost.wait_only_us for r in lane if r.cost]):
            valid = {"synthetic": [], "passive": []}
            state = "expired"
    # 同条件优先使用独立合成校准；绝不把两条分区的不足样本拼成达标。
    group = valid["synthetic"]
    if len(group) < 3 and len(valid["passive"]) > len(group):
        group = valid["passive"]
    if len(group) < 3:
        return Result("partial" if group else state, len(group), errors)
    estimate = _estimate(group)
    return Result("noisy" if estimate.noisy else "ready", len(group), errors, estimate)


class Calibration:
    """单调度器在安全边界写回。磁盘读写由调用方放在执行队列之外。"""

    def __init__(self) -> None:
        self._rows: tuple[Receipt, ...] = ()
        self.reason: Literal["empty", "invalid", "loaded", "updated"] = "empty"

    @classmethod
    def read(cls, path: Path, now: int) -> Self:
        table = cls()
        try:
            with path.open("rb") as stream:
                raw = stream.read(_MAX_BYTES + 1)
            if len(raw) > _MAX_BYTES:
                raise ValueError("成本文件超限")
            data = _File.model_validate_json(raw)
            if any(r.at > now for r in data.rows):
                raise ValueError("本机时钟倒退")
        except FileNotFoundError:
            return table
        except (OSError, ValueError, ValidationError):
            table.reason = "invalid"
            return table
        table._rows = data.rows
        table.reason = "loaded"
        return table

    def observe(
        self, candidate: Profile, *, event: str, at: int, outcome: Outcome,
        profiler: MemoryProfiler | None, delivery: Delivery | None,
        origin: Origin | Literal["probe", "acceptance"],
        source_group: str | None = None, private: bool = False,
    ) -> Outcome | None:
        """读取已完成任务。诊断缺失只标记未校准，不能改变原交付结果。"""
        if private or origin == "probe" or origin == "acceptance":
            return None
        cost = None
        if outcome == "ok":
            try:
                if profiler is None or delivery is None:
                    raise ValueError("缺少计量")
                cost = measure(delivery, candidate.load, profiler.intervals(),
                               expected=candidate.placement)
                if candidate.gpu and not cost.gpu_peak_mib:
                    raise ValueError("缺少显存峰值")
            except (KeyError, TypeError, ValueError, OverflowError):
                outcome, cost = "missing", None
        self.record(candidate, event=event, at=at, outcome=outcome, cost=cost,
                    origin=origin, source_group=source_group)
        return outcome

    def record(
        self, candidate: Profile, *, event: str, at: int, outcome: Outcome,
        cost: Cost | None, origin: Origin, source_group: str | None = None,
        private: bool = False,
    ) -> bool:
        if private:
            return False
        if origin == "synthetic":
            if source_group != CALIBRATION_GROUP or candidate.load.pages != 5:
                raise ValueError("合成来源不在独立校准集")
        elif source_group is not None:
            raise ValueError("普通任务不接收输入标识")
        if cost is not None and (
            (cost.pages, cost.books) != (candidate.load.pages, candidate.load.books)
            or (candidate.gpu and not cost.gpu_peak_mib)
        ):
            raise ValueError("工作量或峰值未核实")
        row = Receipt(
            key=candidate.key, origin=origin, event=event, at=at,
            outcome=outcome, cost=cost,
        )
        if self._rows and at < self._rows[-1].at:
            raise ValueError("本机时钟倒退")
        if any(r.event == event for r in self._rows):
            raise ValueError("重复的计量事件")
        rows = [r for r in self._rows if at - r.at < _TTL_S]
        lane = [r for r in rows if r.key == row.key and r.origin == origin]
        if len(lane) >= _LIMIT:
            rows.remove(lane[0])
        self._rows = (*rows[-(_CAPACITY - 1):], row.model_copy(deep=True))
        self.reason = "updated"
        return True

    def freeze(self, candidates: Iterable[Profile], now: int) -> Frozen:
        keys = {c.key for c in candidates}
        selected = tuple(r for r in self._rows if r.key in keys)
        results = {
            k: _evaluate([r for r in selected if r.key == k], now) for k in keys
        }
        return Frozen(_digest((_checksum(selected), {
            k: asdict(v) for k, v in results.items()
        })), MappingProxyType(results))

    def save(self, path: Path) -> None:
        payload = _File(
            version="K1", rows=self._rows, checksum=_checksum(self._rows),
        ).model_dump_json().encode()
        if len(payload) > _MAX_BYTES:
            raise ValueError("成本文件超限")
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temp = Path(stream.name)
            try:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            except BaseException:
                temp.unlink(missing_ok=True)
                raise
        try:
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
