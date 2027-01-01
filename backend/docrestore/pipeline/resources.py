# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""以单次硬件观测和已授权的执行器回读筛选当前阶段，不启动、停止或重配模型。"""

from __future__ import annotations

import os
import re
import time
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Literal

from docrestore.ocr.gpu_detect import GPUInfo, current_gpus
from docrestore.ocr.hardware_profile import CANVAS_GPU_MIN_MIB
from docrestore.pipeline.config import LLMConfig, PIIConfig


class Stage(StrEnum):
    LAYOUT = "layout"
    GUARD = "guard"
    PRIMARY = "primary"
    REOCR = "reocr"
    PREHEAT = "preheat"
    ENTITY = "entity"
    REFINE = "refine"
    GAP = "gap"
    FINAL = "final"
    PREPARE = "prepare"
    AUDIT = "audit"


LAYOUT = frozenset({Stage.LAYOUT, Stage.GUARD})
LANGUAGE = frozenset({Stage.REFINE, Stage.FINAL, Stage.GAP})
LOCAL = frozenset({Stage.PREPARE, Stage.ENTITY, Stage.AUDIT})
Mode = Literal["photo", "pdf", "code", "ppt"]


@dataclass(frozen=True)
class Demand:
    required: frozenset[Stage]
    conditional: frozenset[Stage]
    reused: frozenset[Stage]

    @property
    def needs_llm(self) -> bool:
        return bool((self.required | self.conditional) & LANGUAGE)


def demand(
    mode: Mode, llm: LLMConfig, pii: PIIConfig, *,
    verified: frozenset[Stage] = frozenset(),
    gaps: bool | None = None, supports_reocr: bool = True,
) -> Demand:
    """分阶段调用，verified 仅来自已验真命中。候选命中与仅构造客户端不构成调用。"""
    work = {Stage.PRIMARY}
    possible: set[Stage] = set()
    if mode == "photo":
        work.update(LAYOUT, (Stage.PREPARE, Stage.AUDIT))
    if (pii.enable and pii.ner_backend != "none"
            and (pii.redact_org_name or pii.redact_person_name)):
        work.add(Stage.ENTITY)
    if llm.model and llm.enable_refine:
        work.add(Stage.REFINE)
        if mode in ("photo", "pdf"):
            if llm.enable_final_refine:
                possible.add(Stage.FINAL)
            if llm.enable_gap_fill and gaps is not False and supports_reocr:
                (work if gaps else possible).update((Stage.GAP, Stage.REOCR))
    reused = (work | possible) & (verified - LOCAL)
    return Demand(frozenset(work - reused), frozenset(possible - reused),
                  frozenset(reused))


@dataclass(frozen=True)
class Card:
    index: int
    pci: str | None = field(repr=False)
    total_mib: int
    free_mib: int | None
    # 仅含尚未体现在 free 中的承诺，已驻留部分不再重复扣。
    promised_mib: int = 0
    margin_mib: int = 0
    foreign: bool | None = None

    @property
    def physical_address(self) -> str | None:
        """两个来源都返回 N/A 不能证明同一张卡。"""
        if self.pci and re.fullmatch(
            r"[0-9a-f]{4,8}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]", self.pci,
        ):
            return self.pci
        return None

    @property
    def available(self) -> int | None:
        if (self.free_mib is None or self.free_mib > self.total_mib
                or min(self.free_mib, self.promised_mib, self.margin_mib) < 0):
            return None
        return self.free_mib - self.promised_mib - self.margin_mib


def visible(mask: str | None, indices: Sequence[int]) -> tuple[int, ...] | None:
    """只证明数字掩码。空串表示不可见，未知标识或缺卡不推测后面的逻辑序号。"""
    if mask == "":
        return ()
    if mask is None:
        return tuple(sorted(indices))
    fields = mask.split(",")
    if any(not re.fullmatch(r"0|[1-9][0-9]{0,2}", s) for s in fields):
        return None
    order = tuple(int(s) for s in fields)
    if len(order) != len(set(order)) or not set(order) <= set(indices):
        return None
    return order


@dataclass(frozen=True)
class Snapshot:
    epoch: int
    measured_ns: int
    cores: int | None
    ram_mib: int | None
    cards: tuple[Card, ...]
    allowed: tuple[int, ...] | None
    committed_threads: int = 0
    committed_ram_mib: int = 0

    def card(self, index: int) -> Card | None:
        found = [c for c in self.cards if c.index == index]
        return found[0] if len(found) == 1 else None


def _host_capacity() -> tuple[int | None, int | None]:
    """Linux 本机可见资源，考虑亲和范围和可访问的 cgroup v2 上限。"""
    try:
        cores = len(os.sched_getaffinity(0))
        line = (s for s in Path("/proc/meminfo").read_text().splitlines()
                if s.startswith("MemAvailable:"))
        ram = int(next(line).split()[1]) // 1024
        group = Path("/sys/fs/cgroup")
        if (group / "cgroup.controllers").is_file():
            membership = next(s[3:] for s in Path("/proc/self/cgroup").read_text()
                              .splitlines() if s.startswith("0::/"))
            node = (group / membership.lstrip("/")).resolve()
            if not node.is_relative_to(group) or not node.is_dir():
                return None, None
            while True:
                if (node / "cpu.max").is_file():
                    quota, period = (node / "cpu.max").read_text().split()
                    if quota != "max":
                        cores = min(cores, int(quota) // int(period))
                if (node / "memory.max").is_file():
                    cap = (node / "memory.max").read_text().strip()
                    if cap != "max":
                        used = int((node / "memory.current").read_text())
                        ram = min(ram, max(0, int(cap) - used) // 2**20)
                if node == group:
                    break
                node = node.parent
        return cores, ram
    except (OSError, AttributeError, ValueError, StopIteration, IndexError,
            ZeroDivisionError):
        return None, None


def snapshot(
    epoch: int, *, margin_mib: int, inventory: Sequence[GPUInfo] | None = None,
) -> Snapshot:
    """在工作线程捕获，不修改推荐卡缓存。无持有者旁证时，外部占用按未知处理。"""
    t = time.monotonic_ns()
    cores, ram = _host_capacity()
    devices = current_gpus() if inventory is None else inventory
    boards = tuple(
        Card(int(g.index), g._pci, g.memory_total_mb, g.memory_free_mb,
             margin_mib=margin_mib)
        for g in devices if re.fullmatch(r"0|[1-9][0-9]{0,2}", g.index)
    )
    order = visible(os.getenv("CUDA_VISIBLE_DEVICES"), [b.index for b in boards])
    return Snapshot(epoch, t, cores, ram, boards, order)


class Owner(StrEnum):
    PROCESS = "process"
    UNIT = "fixed_unit"
    EXTERNAL = "external"
    REMOTE = "independent"


class Verdict(StrEnum):
    READY = "ready"
    WAIT = "wait"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Settings:
    """服务端已验证的工作参数，不含端点、正文、密钥或路径。空设备元组表示无需本机卡。"""

    model: str
    runtime: str
    precision: str
    devices: tuple[int, ...] | None
    threads: int | None
    slots: int | None
    context: int | None
    offload: int | None


@dataclass(frozen=True)
class Request:
    task: int
    stage: Stage
    target: Settings
    owner: Owner
    authorized: bool
    generation: int
    pinned: bool = False
    concurrent: int = 1
    # 当前批次的像素总量，非图像阶段为零。
    pixels: int = 0


@dataclass(frozen=True)
class Binding:
    """执行器确认的本次设置；不能把启动参数复制为回读结果。"""

    actual: Settings
    owner: Owner
    generation: int
    epoch: int
    # 子进程可见物理序号、各执行器实际逻辑序号和物理位置信息分别核对。
    mask: tuple[int, ...] | None
    logical: tuple[int, ...] | None
    locations: tuple[str, ...] | None = field(repr=False)
    # 服务端分配，与用户模型别名无关。一次执行器重启沿用编号、递增代次。
    executor: int
    ready: bool = True
    independent: bool = False


@dataclass(frozen=True)
class Peak:
    """同一执行配置下的增量上界，单位 MiB。并发组必须是同一个实测窗口。"""

    ram_mib: int
    weights_mib: int
    context_mib: int
    transient_mib: int
    window: int
    binding: Settings
    concurrent: int = 1
    pixels: int = 0

    @property
    def vram_mib(self) -> int:
        return max(self.weights_mib + self.context_mib, self.transient_mib)


@dataclass(frozen=True)
class Step:
    request: Request
    binding: Binding | None
    peak: Peak | None


@dataclass(frozen=True)
class Plan:
    name: str
    # 组内阶段同时可运行；组间以已确认排空的资源边界分开。
    groups: tuple[tuple[Step, ...], ...]
    batch: int | None = None


@dataclass(frozen=True)
class Result:
    plan: Plan
    verdict: Verdict
    reason: str


@dataclass(frozen=True)
class Options:
    usable: tuple[Plan, ...]
    excluded: tuple[Result, ...]
    aliases: tuple[tuple[str, str], ...]


Problem = tuple[Verdict, str]


def _mapping(hardware: Snapshot, proof: Binding) -> Problem | None:
    devices = proof.actual.devices
    if devices is None:
        return Verdict.UNKNOWN, "placement_unknown"
    if not devices:
        if proof.logical or proof.locations:
            return Verdict.UNAVAILABLE, "unexpected_gpu"
        return None
    mask = proof.mask
    if hardware.allowed is None or mask is None or not proof.logical:
        return Verdict.UNKNOWN, "mapping_unknown"
    if (len(set(devices)) != len(devices) or len(set(mask)) != len(mask)
            or not set(mask) <= set(hardware.allowed)
            or any(i < 0 or i >= len(mask) for i in proof.logical)
            or tuple(mask[i] for i in proof.logical) != devices):
        return Verdict.UNAVAILABLE, "mapping_changed"
    return _locations(hardware, devices, proof.locations)


def _locations(
    hardware: Snapshot, devices: tuple[int, ...], locations: tuple[str, ...] | None,
) -> Problem | None:
    if not locations:
        return Verdict.UNKNOWN, "physical_unknown"
    if len(locations) != len(devices) or len(set(locations)) != len(devices):
        return Verdict.UNAVAILABLE, "device_count_changed"
    for index, physical in zip(devices, locations, strict=True):
        board = hardware.card(index)
        if board is None:
            return Verdict.UNAVAILABLE, "gpu_missing"
        if board.physical_address is None:
            return Verdict.UNKNOWN, "physical_unknown"
        if board.pci != physical:
            return Verdict.UNAVAILABLE, "physical_changed"
        if sum(c.pci == physical for c in hardware.cards) != 1:
            return Verdict.UNKNOWN, "physical_unknown"
    return None


def _identity(hardware: Snapshot, step: Step) -> Problem | None:
    request, proof = step.request, step.binding
    if not request.authorized:
        return Verdict.UNAVAILABLE, "not_authorized"
    if proof is None:
        return Verdict.UNKNOWN, "missing_binding"
    if request.owner != proof.owner:
        return Verdict.UNAVAILABLE, "owner_changed"
    if min(proof.generation, proof.epoch, request.task, proof.executor) <= 0:
        return Verdict.UNKNOWN, "generation_unknown"
    if proof.epoch != hardware.epoch or proof.generation != request.generation:
        return Verdict.UNKNOWN, "generation_changed"
    if not proof.ready:
        return Verdict.WAIT, "not_ready"
    active = proof.actual
    if proof.owner != Owner.PROCESS and request.stage not in LANGUAGE:
        return Verdict.UNAVAILABLE, "unsupported_owner"
    if request.target != active:
        return Verdict.UNAVAILABLE, "settings_changed"
    return _limits(request, proof) or _mapping(hardware, proof)


def _limits(request: Request, proof: Binding) -> Problem | None:
    active = proof.actual
    if not active.model or not active.runtime or not active.precision:
        return Verdict.UNKNOWN, "identity_unknown"
    if proof.owner == Owner.REMOTE and (
        not proof.independent or active.devices != ()
    ):
        return Verdict.UNKNOWN, "sharing_unknown"
    if active.threads is None or active.slots is None:
        return Verdict.UNKNOWN, "limits_unknown"
    if active.threads < (0 if proof.owner == Owner.REMOTE else 1):
        return Verdict.UNAVAILABLE, "invalid_threads"
    if request.concurrent < 1 or active.slots < request.concurrent:
        return Verdict.UNAVAILABLE, "slots_exceeded"
    if request.stage in LANGUAGE:
        if active.context is None or active.context <= 0:
            return Verdict.UNKNOWN, "context_unknown"
        if proof.owner != Owner.REMOTE and active.offload is None:
            return Verdict.UNKNOWN, "offload_unknown"
    if request.stage in LOCAL and active.devices:
        return Verdict.UNAVAILABLE, "host_only"
    return None


def _shared(group: tuple[Step, ...]) -> Problem | None:
    owners: dict[int, Binding] = {}
    use: Counter[int] = Counter()
    for step in group:
        proof = step.binding
        if not proof or proof.executor < 1:
            return Verdict.UNKNOWN, "missing_binding"
        owner = owners.setdefault(proof.executor, proof)
        if owner.generation != proof.generation:
            return Verdict.UNKNOWN, "generation_changed"
        if owner != proof:
            return Verdict.UNAVAILABLE, "inconsistent_runtime"
        use[proof.executor] += step.request.concurrent
        if use[proof.executor] > (proof.actual.slots or 0):
            return Verdict.UNAVAILABLE, "slots_exceeded"
    return None


def _capacity(hardware: Snapshot, group: tuple[Step, ...]) -> Problem | None:
    threads, ram = hardware.committed_threads, hardware.committed_ram_mib
    if min(threads, ram) < 0:
        return Verdict.UNKNOWN, "invalid_commitment"
    needed: Counter[int] = Counter()
    floors: set[int] = set()
    windows: dict[int, int] = {}
    for step in group:
        peak = step.peak
        cfg = step.request.target
        if (step.request.pixels < 0
                or (step.request.stage in LAYOUT and not step.request.pixels)):
            return Verdict.UNKNOWN, "pixels_unknown"
        if (not peak or peak.binding != cfg or peak.window <= 0
                or step.request.concurrent > peak.concurrent
                or step.request.pixels > peak.pixels):
            return Verdict.UNKNOWN, "peak_unknown"
        gpu_peak = (peak.weights_mib, peak.context_mib, peak.transient_mib)
        if min(peak.ram_mib, *gpu_peak) < 0 or (cfg.devices and not peak.vram_mib):
            return Verdict.UNKNOWN, "invalid_peak"
        if step.request.owner != Owner.REMOTE:
            threads += cfg.threads or 0
            ram += peak.ram_mib
        for index in cfg.devices or ():
            if windows.setdefault(index, peak.window) != peak.window:
                return Verdict.UNKNOWN, "unproven_overlap"
            # 每卡独立上界，不能未经证明把模型内存平均分给多张卡。
            needed[index] += peak.vram_mib
            if step.request.stage in LAYOUT:
                floors.add(index)
    return _host_check(hardware, threads, ram) or _gpu_check(
        hardware, needed, floors,
    )


def _host_check(hardware: Snapshot, threads: int, ram: int) -> Problem | None:
    if hardware.cores is None or hardware.ram_mib is None:
        return Verdict.UNKNOWN, "host_unknown"
    if hardware.cores < threads:
        return Verdict.WAIT, "cpu_busy"
    if hardware.ram_mib < ram:
        return Verdict.WAIT, "ram_low"
    return None


def _gpu_check(
    hardware: Snapshot, needed: Counter[int], floors: set[int],
) -> Problem | None:
    for index, required in needed.items():
        board = hardware.card(index)
        if board is None or board.available is None:
            return Verdict.UNKNOWN, "memory_unknown"
        if board.foreign is None:
            return Verdict.UNKNOWN, "ownership_unknown"
        if board.foreign:
            return Verdict.WAIT, "foreign_holder"
        if (index in floors and board.free_mib is not None
                and board.free_mib < CANVAS_GPU_MIN_MIB):
            return Verdict.WAIT, "memory_low"
        if required > board.available:
            return Verdict.WAIT, "peak_exceeds_headroom"
    return None


def assess(
    hardware: Snapshot, plan: Plan, *, now_ns: int, max_age_ns: int,
) -> Result:
    """对照同次、同代次的绑定与在途承诺。等待后必须重新取得快照。"""
    if not 0 <= now_ns - hardware.measured_ns <= max_age_ns:
        return Result(plan, Verdict.UNKNOWN, "stale_snapshot")
    if (not plan.groups or any(not group for group in plan.groups)
            or (plan.batch is not None and not 1 <= plan.batch <= 4)):
        return Result(plan, Verdict.UNAVAILABLE, "invalid_plan")
    for group in plan.groups:
        for step in group:
            problem = _identity(hardware, step)
            if problem:
                return Result(plan, *problem)
        error = _shared(group) or _capacity(hardware, group)
        if error:
            return Result(plan, *error)
    return Result(plan, Verdict.READY, "verified")


def _contract(plan: Plan, required: Sequence[Request]) -> Problem | None:
    """只在同一工作量内比较，防止候选通过少做、换模型或替换授权变快。"""
    expected = {(r.task, r.stage): r for r in required}
    if not expected or len(expected) != len(required):
        return Verdict.UNAVAILABLE, "invalid_workload"
    for group in plan.groups:
        for step in group:
            r = step.request
            base = expected.pop((r.task, r.stage), None)
            if not base or base.pixels != r.pixels:
                return Verdict.UNAVAILABLE, "workload_changed"
            if not base.authorized:
                return Verdict.UNAVAILABLE, "not_authorized"
            if (base.owner, base.generation) != (r.owner, r.generation):
                return Verdict.UNAVAILABLE, "owner_changed"
            if (base.pinned or r.owner != Owner.PROCESS) and (
                base.target != r.target or base.concurrent != r.concurrent
            ):
                return Verdict.UNAVAILABLE, "pinned"
            if (base.target.model != r.target.model
                    or base.target.precision != r.target.precision):
                return Verdict.UNAVAILABLE, "model_changed"
    return (Verdict.UNAVAILABLE, "workload_changed") if expected else None


def options(
    hardware: Snapshot, candidates: Iterable[Plan], *, required: Sequence[Request],
    now_ns: int, max_age_ns: int,
) -> Options:
    """相同实际调度只保留一份，不把别名、进程号或测试轮次当成不同策略。"""
    usable: list[Plan] = []
    seen: dict[object, str] = {}
    excluded: list[Result] = []
    aliases: list[tuple[str, str]] = []
    for plan in candidates:
        mismatch = _contract(plan, required)
        if mismatch:
            excluded.append(Result(plan, *mismatch))
            continue
        result = assess(hardware, plan, now_ns=now_ns, max_age_ns=max_age_ns)
        if result.verdict != Verdict.READY:
            excluded.append(result)
            continue
        actions = tuple(
            frozenset((s.request.task, s.request.stage, s.request.owner,
                       s.request.target, s.request.concurrent) for s in group)
            for group in plan.groups
        )
        key = (plan.batch, actions)
        if key in seen:
            aliases.append((plan.name, seen[key]))
        else:
            usable.append(plan)
            seen[key] = plan.name
    return Options(tuple(usable), tuple(excluded), tuple(aliases))
