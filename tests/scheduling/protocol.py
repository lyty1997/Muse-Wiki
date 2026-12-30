# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""B 的锁定输入与独立判据。禁止导入生产调度器或用它的决策作为期望。"""

from __future__ import annotations

import hashlib
import json
import math
import statistics
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .inputs import expected_digest

Version = Literal["298.1"]
Verdict = Literal["PASS", "FAIL", "PENDING"]
VERSION: Version = "298.1"
# 毫秒。按同一观察端的 50 ms 轮询和两次边沿误差设绝对容差。
TOLERANCE = 100
STRATEGIES = ("whole", "page", "four", "auto")
PHOTOS = ("Q0", "Q1", "Q2", "Q3", "Q4", "Q5", "Q6", "Q7-", "Q7+", "Q8a", "Q8b")
MIXED = tuple(f"M{i}" for i in range(1, 7))


@dataclass(frozen=True)
class Work:
    """一个可独立交付的任务。页序从 1 起，推理与命中集合互补。"""

    name: str
    pages: int
    mp: int
    cold: tuple[int, ...]
    offset_ms: int = 0
    refine: bool = False
    cancelled: bool = False


@dataclass(frozen=True)
class Cell:
    name: str
    tasks: tuple[Work, ...]
    strategies: tuple[str, ...]
    max_s: int
    max_wait_s: int

    def order(self, turn: int) -> tuple[str, ...]:
        """按轮换起点交错运行，每一策略在同一轮只出现一次。"""
        start = (turn - 1) % len(self.strategies)
        return self.strategies[start:] + self.strategies[:start]


def _photo(case: str) -> Cell:
    pages = 100 if case in {"Q3", "Q4", "Q5", "Q6"} else 50
    if case in {"Q0", "Q1"}:
        pages = 2
    mp = 48 if case in {"Q4", "Q5", "Q6"} else 12 if pages > 2 else 0
    cold = tuple(range(1, pages + 1))
    if case in ("Q1", "Q5"):
        cold = ()
    elif case == "Q6":
        cold = (51,)
    offsets = (2000, 1000, 0) if case == "Q8b" else (0, 0, 0)
    jobs = [Work("book", pages, mp, cold, offsets[0])]
    if case in ("Q8a", "Q8b"):
        jobs.extend([
            Work("short", 2, 12, (1, 2), offsets[1]),
            Work("local", 2, 0, (1, 2), offsets[2], refine=True),
        ])
    strategies: tuple[str, ...] = STRATEGIES
    if case in ("Q0", "Q2", "Q4"):
        strategies += ("cpu", "gpu")
    budget = {"Q0": 360, "Q1": 60, "Q2": 3600, "Q3": 2400,
              "Q4": 10800, "Q5": 1800, "Q6": 2100}.get(case, 4200)
    wait = {2: 180, 50: 1800, 100: 3600}[pages]
    return Cell(case, tuple(jobs), strategies, budget, min(wait, budget))


def _mixed(case: str) -> Cell:
    tasks: list[Work] = []
    for i, (job, size) in enumerate(zip("ABCD", (22, 2, 14, 2), strict=True)):
        delay = i * 1000 if case == "M3" else (3 - i) * 1000 if case == "M4" else 0
        cancelled = job == "B" and case == "M6"
        cold: tuple[int, ...] = ()
        if case in ("M1", "M6") and job != "D" and not cancelled:
            cold = tuple(range(1, size + 1))
        elif job == "A" and case == "M5":
            cold = (11,)
        tasks.append(Work(job, size, 12, cold, delay, job != "B", cancelled))
    return Cell(case, tuple(tasks), STRATEGIES, 3600, 1800)


def matrix() -> dict[str, Cell]:
    cells = [_photo(case) for case in PHOTOS] + [_mixed(case) for case in MIXED]
    for size in ("2", "22", "2+22+14"):
        for change in ("cold", "warm", "edit"):
            single: list[Work] = []
            for index, pages in enumerate(map(int, size.split("+"))):
                cold = tuple(range(1, pages + 1)) if change == "cold" else ()
                if change == "edit" and index == 0:
                    cold = (1,)
                single.append(Work(str(index), pages, 12, cold))
            cells.append(Cell(
                f"T{size}-{change}", tuple(single), STRATEGIES, 1800, 900,
            ))
    return {cell.name: cell for cell in cells}


def protocol_digest() -> str:
    digest = hashlib.sha256()
    for name in ("photos.py", "inputs.py", "protocol.py", "events.py"):
        data = Path(__file__).with_name(name).read_bytes()
        digest.update(data.replace(b"\r\n", b"\n"))
    for cell in matrix().values():
        digest.update(json.dumps(asdict(cell), sort_keys=True).encode())
    return digest.hexdigest()


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Delivery(_Record):
    """独立观察端给出的页序和时间，时间相对同组第一次受理。"""

    name: str
    accepted: int = Field(ge=0)
    wait: int = Field(ge=0)
    first_call: int | None
    internal: int | None
    verified: int | None
    first_read: int | None
    last_read: int | None
    pp: list[int]
    guard: list[int]
    vl: list[int]
    pp_hits: list[int]
    vl_hits: list[int]
    audited: list[int]
    delivered: list[int]
    bound: bool
    current: bool
    quality: bool
    authorized: bool
    released: bool
    cancelled: bool
    refinement_checked: bool
    refine_calls: int = Field(default=0, ge=0)
    segment_hits: int = Field(default=0, ge=0)
    final_hits: int = Field(default=0, ge=0)
    batches: list[int]
    handoff: int | None
    last_prepared: int | None
    selected: Literal["cpu", "gpu", "none"]
    actual: Literal["cpu", "gpu", "unknown", "none"]
    primary: Literal["gpu", "none", "unknown"]

    def validate_work(self, work: Work) -> None:
        if not (self.authorized and self.quality and self.released):
            raise ValueError("授权、质量、进程或资源终态失守")
        if self.name != work.name or self.cancelled != work.cancelled:
            raise ValueError("身份或终态不符")
        all_pages = list(range(1, work.pages + 1))
        infer = list(work.cold)
        cached = [i for i in all_pages if i not in infer]
        if work.cancelled:
            work_done = any((
                self.pp, self.guard, self.vl, self.pp_hits, self.vl_hits,
                self.batches, self.delivered, self.audited, self.refine_calls,
                self.segment_hits, self.final_hits, self.current,
            ))
            if (self.primary, self.actual) != ("none", "none") or work_done or any(
                t is not None for t in (
                self.first_call, self.internal, self.first_read, self.last_read,
                self.verified, self.handoff, self.last_prepared,
                )
            ):
                raise ValueError("排队取消后出现执行或交付")
            return
        if (self.delivered != all_pages or self.audited != all_pages
                or self.pp != infer or self.guard != infer or self.vl != infer
                or self.pp_hits != cached or self.vl_hits != cached):
            raise ValueError("漏页、漏做、错误复用或交付错序")
        if not self.current or (work.refine and not self.refinement_checked):
            raise ValueError("旧稿、来源或精修不合格")
        self._refinement(work)
        if sum(self.batches) != work.pages or min(self.batches) < 1:
            raise ValueError("批次页数不守恒")
        self._timing(bool(infer))

    def _refinement(self, work: Work) -> None:
        if not work.refine:
            if self.refine_calls or self.segment_hits or self.final_hits:
                raise ValueError("纯识别意外精修")
        elif work.cold:
            if not self.refine_calls:
                raise ValueError("缺少应有的精修请求")
        elif self.refine_calls or not self.segment_hits or self.final_hits != 1:
            raise ValueError("完整预填未命中或重复请求")

    def _timing(self, has_call: bool) -> None:
        if (self.internal is None or self.verified is None or self.first_read is None
                or self.last_read is None
                or not self.accepted <= self.internal <= self.verified
                <= self.first_read <= self.last_read):
            raise ValueError("交付过早或没有本轮可读证据")
        if has_call != (self.first_call is not None):
            raise ValueError("首张调用与实际工作量不一致")
        if self.first_call is not None and not (
            self.accepted <= self.first_call <= self.verified
        ):
            raise ValueError("首张调用不在本轮")
        if self.wait > self.last_read - self.accepted:
            raise ValueError("累计等待超过墙钟")
        if (self.handoff is None or self.last_prepared is None
                or not self.accepted <= self.handoff <= self.internal
                or not self.handoff <= self.last_prepared <= self.verified):
            raise ValueError("交接时刻或前置终态缺失")
        self._devices(has_call)
        if self.first_call is not None and self.first_call < self.handoff:
            raise ValueError("尚未交接输入就提前推理")
        if self.vl and self.vl[0] == 1 and (
            self.first_call is None or self.first_call > self.internal
        ):
            raise ValueError("首张推理晚于首段结果")

    def _devices(self, has_call: bool) -> None:
        if has_call and "none" in (self.primary, self.actual, self.selected):
            raise ValueError("缺少推理设备")
        if has_call and self.actual != "unknown" and self.actual != self.selected:
            raise ValueError("选中与实际设备不符")
        if not has_call and (self.primary != "none" or self.actual != "none"):
            raise ValueError("全命中时虚报设备推理")


class Trial(_Record):
    """候选名称和执行侧回读的计划指纹分开，等价计划只算一次。"""

    strategy: str
    plan: str = Field(min_length=1)
    turn: int = Field(ge=1, le=6)
    tasks: list[Delivery]
    inputs: str = Field(min_length=1)
    environment: str = Field(min_length=1)
    minimum_free_mib: int = Field(ge=0)
    admission_free_mib: int | None = Field(ge=0)
    minimum_ram_mib: int = Field(ge=0)
    scratch_mib: int = Field(ge=0)
    valid_samples: bool
    physical: bool
    isolated: bool
    unexpected_failures: int = Field(ge=0)
    gaps: list[int] = Field(default_factory=list)
    recovered_retries: int = Field(default=0, ge=0)
    queued_prewarm: bool = False

    def execution(self) -> tuple[tuple[str, str, tuple[int, ...]], ...]:
        """以执行侧回读为准。只改计划名不会产生新的固定策略。"""
        return tuple(
            (t.actual, t.primary, tuple(t.batches))
            for t in self.tasks if not t.cancelled
        )

    def metrics(self, cell: Cell) -> dict[str, float]:
        self._validate_limits(cell)
        report: dict[str, float] = {}
        finished = 0
        pages = 0
        for item, work in zip(self.tasks, cell.tasks, strict=True):
            item.validate_work(work)
            if abs(work.offset_ms - item.accepted) > TOLERANCE:
                raise ValueError("提交顺序或间隔错误")
            if item.wait > cell.max_wait_s * 1000:
                raise ValueError("超出最长等待")
            report[f"wait-{work.name}"] = item.wait
            if work.cancelled:
                continue
            self._check_execution(item, work, cell)
            if item.first_read is None or item.last_read is None:
                raise ValueError("缺可读时间")
            report[f"first-{work.name}"] = item.first_read - item.accepted
            report[f"complete-{work.name}"] = item.last_read - item.accepted
            finished = max(finished, item.last_read)
            pages += work.pages
        if not 0 < finished <= cell.max_s * 1000:
            raise ValueError("墙钟异常或超时")
        report["wall"] = finished
        report["pages_min"] = 60_000 * pages / finished
        books = sum(not t.cancelled for t in self.tasks)
        report["books_hour"] = 3_600_000 * books / finished
        report["first"] = min(
            t.first_read for t in self.tasks if t.first_read is not None
        )
        return report

    def _check_execution(self, task: Delivery, work: Work, cell: Cell) -> None:
        if self.strategy == "page" and max(task.batches) != 1:
            raise ValueError("按页计划未执行")
        if self.strategy == "four" and max(task.batches) > 4:
            raise ValueError("超过四页上限")
        if self.strategy in ("whole", "gpu", "cpu") and task.batches != [work.pages]:
            raise ValueError("整册对照分批")
        expected = "cpu" if cell.name == "Q7-" or self.strategy == "cpu" else "gpu"
        if work.cold and task.selected != expected:
            raise ValueError("画布前置策略执行不符")
        if (cell.name in ("Q2", "Q3", "Q4") and self.strategy in ("page", "four")
                and (task.first_call is None or task.last_prepared is None
                     or task.first_call >= task.last_prepared)):
            raise ValueError("分批未观察到末批前的主识别")
        if len(task.batches) == 1 and task.handoff != task.last_prepared:
            raise ValueError("整册对照提前交接")

    def _validate_limits(self, cell: Cell) -> None:
        if self.strategy not in cell.strategies or len(self.tasks) != len(cell.tasks):
            raise ValueError("错误策略或任务数")
        if self.inputs != expected_digest(cell.name):
            raise ValueError("输入不符合冻结清单")
        expected = ([1, 2, 3], 1, True) if cell.name == "M6" else ([], 0, False)
        if (self.gaps, self.recovered_retries, self.queued_prewarm) != expected:
            raise ValueError("异常注入与回放不符")
        if min(t.accepted for t in self.tasks) != 0:
            raise ValueError("受理时间未归零")
        if (self.unexpected_failures or self.minimum_free_mib < 512
                or self.minimum_ram_mib < 32768 or self.scratch_mib > 16384):
            raise ValueError("资源预算或失败率不合格")
        if self.admission_free_mib is not None:
            value = self.admission_free_mib
            if cell.name == "Q7-" and not 3584 <= value < 4096:
                raise ValueError("未在低余量区间实测")
            if cell.name == "Q7+" and not 4096 <= value <= 4608:
                raise ValueError("未在高余量区间实测")
            if value < 4096 and any(t.selected == "gpu" and t.pp for t in self.tasks):
                raise ValueError("低于前置显存门槛")


@dataclass(frozen=True)
class Distribution:
    median: float
    p95: float
    noisy: bool


def distribution(samples: list[float]) -> Distribution:
    if not samples or any(not math.isfinite(x) or x < 0 for x in samples):
        raise ValueError("计时样本无效")
    median = statistics.median(samples)
    tail = sorted(samples)[math.ceil(len(samples) * 0.95) - 1]
    return Distribution(median, tail, tail > 1.5 * median)


def _compare(
    groups: dict[str, dict[str, Distribution]], cell: Cell,
) -> list[str]:
    errors: list[str] = []
    current, safe = groups["auto"], groups["whole"]
    for key, baseline in safe.items():
        auto = current[key]
        if key in ("pages_min", "books_hour"):
            if auto.median < baseline.median * 0.95:
                errors.append("相对同量安全基线吞吐不足")
            continue
        if key.startswith("wait-"):
            if auto.p95 > baseline.p95 * 1.1 + TOLERANCE:
                errors.append(key)
            continue
        if (auto.p95 > baseline.p95 * 1.1 or auto.median > baseline.median * 1.1):
            errors.append(key)
    errors.extend(_against_best(groups, cell))
    return errors


def _against_best(
    groups: dict[str, dict[str, Distribution]], cell: Cell,
) -> list[str]:
    current = groups["auto"]
    errors: list[str] = []
    fixed = [g for name, g in groups.items() if name != "auto"]
    if current["pages_min"].median < 0.95 * max(g["pages_min"].median for g in fixed):
        errors.append("相对合格固定策略吞吐不足")
    for job in cell.tasks:
        if not job.cancelled:
            key = f"first-{job.name}"
            if current[key].median > 1.1 * min(g[key].median for g in fixed):
                errors.append(f"交互延迟偏高 {job.name}")
    return errors


class Report(_Record):
    version: Version
    digest: str
    case: str
    runs: list[Trial]

    def _gaps(self, cell: Cell) -> list[str]:
        missing: set[str] = set()
        for row in self.runs:
            if not (row.physical and row.isolated and row.valid_samples):
                missing.add("实机、独占或采样证据不足")
            if row.admission_free_mib is None:
                missing.add("缺少准入时余量")
            for job in row.tasks:
                if not job.bound or "unknown" in (job.primary, job.actual):
                    missing.add("执行与物理设备未核实")
        if {row.strategy for row in self.runs} != set(cell.strategies):
            missing.add("缺少适用的策略对照")
        expected_order = [
            (i, name) for i in sorted({r.turn for r in self.runs})
            for name in cell.order(i)
        ]
        if [(r.turn, r.strategy) for r in self.runs] != expected_order:
            missing.add("未按轮次交替或顺序缺失")
        fixed = [r for r in self.runs if r.strategy != "auto"]
        if len({r.plan for r in fixed}) < 2 or len({r.execution() for r in fixed}) < 2:
            missing.add("缺少两个执行不同的固定策略")
        return sorted(missing)

    def _group(
        self, cell: Cell, missing: list[str],
    ) -> dict[str, dict[str, Distribution]]:
        data: dict[str, dict[int, dict[str, float]]] = {}
        for trial in self.runs:
            turns = data.setdefault(trial.strategy, {})
            if trial.turn in turns:
                raise ValueError("重复试次")
            turns[trial.turn] = trial.metrics(cell)
        output: dict[str, dict[str, Distribution]] = {}
        for strategy, turns in data.items():
            if sorted(turns) not in ([1, 2, 3], [1, 2, 3, 4, 5, 6]):
                missing.append("试次不足或不连续")
                continue
            plans = {
                (row.plan, row.execution())
                for row in self.runs if row.strategy == strategy
            }
            if len(plans) != 1 and strategy != "auto":
                missing.append("固定计划在重复中改变")
            values = [turns[n] for n in sorted(turns)]
            output[strategy] = {
                name: distribution([row[name] for row in values])
                for name in values[0]
            }
        return output

    def judge(self) -> tuple[Verdict, list[str]]:
        if self.digest != protocol_digest() or self.case not in matrix():
            raise ValueError("协议版本或输入格不符")
        cell = matrix()[self.case]
        missing = self._gaps(cell)
        try:
            groups = self._group(cell, missing)
        except ValueError as exc:
            return "FAIL", [str(exc)]
        if len({r.environment for r in self.runs}) != 1:
            missing.append("输入或环境缺少同条件对照")
        if len({sum(t.strategy == s for t in self.runs) for s in groups}) > 1:
            missing.append("未按整格复测")
        if any(row.turn > 3 for row in self.runs):
            first = self.model_copy(update={
                "runs": [r for r in self.runs if r.turn <= 3],
            })
            if not _noisy(first._group(cell, missing)):
                return "FAIL", ["基线稳定时不得追加复测"]
        if _noisy(groups):
            missing.append("存在不稳定的计时分布")
        if missing:
            return "PENDING", missing
        errors = _compare(groups, cell)
        if errors:
            return "FAIL", errors
        return "PASS", []


def _noisy(groups: dict[str, dict[str, Distribution]]) -> bool:
    return any(
        v.noisy and not (k.startswith("wait-") and v.p95 <= TOLERANCE)
        for group in groups.values() for k, v in group.items()
        if k not in ("pages_min", "books_hour")
    )
