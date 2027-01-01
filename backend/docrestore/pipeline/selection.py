# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later


"""以相同交付集合比较有实际控制入口的策略。没有硬件访问和模型副作用。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass, replace

from docrestore.llm.request_budget import GUARD
from docrestore.pipeline import calibration, resources
from docrestore.pipeline.calibration import Estimate, Frozen, Machine, Profile
from docrestore.pipeline.cost_timing import Load
from docrestore.pipeline.flow import Window
from docrestore.pipeline.leases import LeasePool, Ticket, Use
from docrestore.pipeline.objectives import Schedule
from docrestore.pipeline.resources import (
    LANGUAGE, LAYOUT, Owner, Plan, Request, Snapshot, Stage, Step,
)


@dataclass(frozen=True)
class Actions:
    """本服务能落实的参数。设备仅供前置使用，不能切换 OCR 引擎或精修端点。"""

    window: Window
    device: str
    handoff: int | None

    @classmethod
    def fixed(cls, schedule: Schedule) -> Actions:
        prefs = schedule.preferences
        window = Window(
            leaves=prefs.leaves or 4, rotation=prefs.rotation or "book",
            gap_pages=prefs.gap_pages or 1,
        )
        return cls(window, schedule.device, prefs.handoff_pages or None)


@dataclass(frozen=True)
class Route:
    """从持有者取得的本次有效设置。只另外列出同态实测墙钟尚未包含的开销。"""

    plan: Plan
    window: Window = Window()
    queued_us: int = 0
    reload_us: int = 0
    switches: int = 0


@dataclass(frozen=True)
class Inventory:
    """同一时刻的执行证据。safe 是已核准的保守路径，预算针对同一次任务。"""

    hardware: Snapshot
    environment: Machine
    load: Load
    required: tuple[Request, ...]
    safe: Route
    alternatives: tuple[Route, ...]
    # 按独立册登记实际页数，不能以整批总页数代替最大册。
    sizes: tuple[int, ...]
    # 完整请求与生成预留的可信上界（不含 C 额外保留量）。发送时仍按实际请求核算。
    reservations: tuple[tuple[Stage, int], ...] = ()
    current: str | None = None
    max_wait_us: int = 900_000_000
    max_switches: int = 2
    max_age_ns: int = 1_000_000_000


@dataclass(frozen=True)
class Candidate:
    route: Route
    actions: Actions
    profile: Profile
    spare_mib: int

    @property
    def key(self) -> str:
        return self.profile.key

    def reserve(self, actual: Use) -> Use:
        """老入口的设备互斥不能缩小。模型阶段共用一张票时按最大在途需求保留。"""
        stages = _shared(actual.stage)
        parts = [Use.planned(s) for s in _steps(self.route.plan)
                 if s.request.stage in stages]
        if not parts or any(
            (actual.binding and p.binding != actual.binding)
            or (actual.cards and p.cards != actual.cards) for p in parts
        ):
            raise RuntimeError("实际阶段或设备与本次核准范围不符")
        # 显式请求槽按调用逐个占有。服务持有者的实际槽数同时约束不同任务。
        proof, cards = actual.binding, actual.cards
        if actual.calls:
            if any(p.binding != parts[0].binding for p in parts):
                raise RuntimeError("同一请求入口对应多个服务身份")
            proof = parts[0].binding
            # 请求槽原先只登记调用次数。已证实外部服务使用本机卡时补记占用，
            # 不接管启停，不缩小固定单元原本的全卡互斥。
            if cards == ():
                cards = parts[0].cards
        return replace(
            actual, binding=proof, cards=cards,
            threads=max(p.threads for p in (actual, *parts)),
            ram_mib=max(p.ram_mib for p in (actual, *parts)),
            io=max(p.io for p in (actual, *parts)),
        )


@dataclass(frozen=True)
class Score:
    key: str
    first: float
    total: float
    first_tail: int
    total_tail: int
    wait_tail: int
    samples: int
    switches: int
    spare_mib: int
    ram_mib: int
    vram_mib: int | None

    @classmethod
    def measured(cls, item: Candidate, cost: Estimate) -> Score:
        route = item.route
        extra = route.queued_us + route.reload_us
        return cls(
            item.key, cost.first_us + extra, cost.total_us + extra,
            cost.first_tail_us + extra, cost.total_tail_us + extra,
            cost.wait_tail_us + route.queued_us, cost.samples,
            route.switches, item.spare_mib, cost.ram_mib, cost.vram_mib,
        )

    def within(self, safe: Score) -> bool:
        return (
            self.first * 10 <= safe.first * 11
            and self.first_tail * 10 <= safe.first_tail * 11
            and self.total * 10 <= safe.total * 11
            and self.total_tail * 10 <= safe.total_tail * 11
            and self.total * 95 <= safe.total * 100
            and self.wait_tail * 10 <= safe.wait_tail * 11 + 1_000_000
        )


@dataclass(frozen=True)
class Decision:
    winner: Candidate | None
    reason: str
    version: str
    rejected: tuple[tuple[int, str], ...]
    pending: tuple[tuple[str, str], ...]
    ranked: tuple[Score, ...]


def _steps(plan: Plan) -> Iterable[Step]:
    return (step for group in plan.groups for step in group)


def _device(plan: Plan) -> str | None:
    choices = {s.request.target.devices for s in _steps(plan)
               if s.request.stage in LAYOUT}
    if not choices:
        return "auto"
    if len(choices) != 1:
        return None
    devices = choices.pop()
    if devices is None or len(devices) > 1:
        return None
    return f"gpu:{devices[0]}" if devices else "cpu"


def _shared(stage: Stage) -> frozenset[Stage]:
    if stage in LAYOUT:
        return LAYOUT
    if stage in LANGUAGE:
        return LANGUAGE
    return frozenset({stage})


def _admission(
    inventory: Inventory, route: Route, pool: LeasePool, skip: Ticket | None,
    now_ns: int,
) -> str | None:
    active = [t.use for t in pool.active if t is not skip]
    board = inventory.hardware
    actual = replace(
        board,
        committed_threads=board.committed_threads + sum(u.threads for u in active),
        committed_ram_mib=board.committed_ram_mib + sum(u.ram_mib for u in active),
    )
    choices = resources.options(
        actual, [route.plan], required=inventory.required, now_ns=now_ns,
        max_age_ns=inventory.max_age_ns,
    )
    if not choices.usable:
        return choices.excluded[0].reason
    for group in route.plan.groups:
        uses = [Use.planned(step) for step in group]
        if not pool.capacity.fits(active + uses):
            return "lease_capacity"
        for i, use in enumerate(uses):
            if any(use.overlaps(other) for other in uses[:i]):
                return "exclusive_stage"
    return None


def _operable(step: Step, fixed: Request) -> bool:
    r = step.request
    if r.concurrent != fixed.concurrent:
        return False
    if r.stage not in LAYOUT:
        return r.target == fixed.target
    # 画布子进程只接受单卡掩码，进程内始终选择逻辑 0。不能单独改线程或槽数。
    proof, devices = step.binding, r.target.devices
    if devices and (not proof or proof.logical != (0,) or proof.mask != devices):
        return False
    return devices != fixed.target.devices or r.target == fixed.target


def _limits(inventory: Inventory, route: Route) -> str | None:
    if (min(route.switches, route.queued_us, route.reload_us) < 0
            or route.switches > inventory.max_switches
            or route.queued_us > inventory.max_wait_us):
        return "transition_budget"
    reserves = dict(inventory.reservations)
    original = {(r.task, r.stage): r for r in inventory.required}
    service: resources.Binding | None = None
    for step in _steps(route.plan):
        r = step.request
        fixed = original[r.task, r.stage]
        if r.stage in LANGUAGE:
            tokens = reserves.get(r.stage)
            if not tokens or tokens < 1 or tokens + GUARD > (r.target.context or 0):
                return "context_budget"
            if service is not None and service != step.binding:
                return "no_actuator"
            service = step.binding
        # A1 只能操作画布设备和已有编排窗口。H 的理论能力不等于本执行器能修改服务。
        if not _operable(step, fixed):
            return "no_actuator"
    return None


def _actions(schedule: Schedule, inv: Inventory, route: Route) -> Actions | None:
    device = _device(route.plan)
    prefs, window = schedule.preferences, route.window
    batch = route.plan.batch
    if (device is None or (device != "auto" and schedule.device not in ("auto", device))
            or prefs.handoff_pages not in (None, batch or 0)
            or prefs.gap_pages not in (None, window.gap_pages)
            or prefs.rotation not in (None, window.rotation)
            or prefs.leaves not in (None, window.leaves)):
        return None
    stages = {r.stage for r in inv.required}
    rotation = any(r.stage in LANGUAGE and r.owner == Owner.UNIT for r in inv.required)
    actual = window.model_copy(update={
        "rotation": window.rotation if rotation else "book",
        "gap_pages": window.gap_pages if Stage.REOCR in stages else 1,
        "leaves": min(len(inv.sizes), window.leaves),
    })
    return Actions(actual, device, batch if inv.load.mode == "photo" else None)


def _spare(inventory: Inventory, plan: Plan) -> int:
    board = inventory.hardware
    free = (board.ram_mib or 0) - board.committed_ram_mib
    spare = free
    for group in plan.groups:
        used: dict[int, int] = {}
        mem = 0
        for step in group:
            assert step.peak is not None
            if step.request.owner != Owner.REMOTE:
                mem += step.peak.ram_mib
            for card in step.request.target.devices or ():
                used[card] = used.get(card, 0) + step.peak.vram_mib
        spare = min(spare, free - mem)
        for card, total in used.items():
            gpu = board.card(card)
            if gpu and gpu.available is not None:
                spare = min(spare, gpu.available - total)
    return spare


def _fingerprint(inv: Inventory, route: Route, effective: Actions) -> Profile:
    version = json.dumps((
        "A1", inv.environment.algorithm, inv.sizes, effective.window.model_dump(),
        sorted(inv.reservations),
    ), sort_keys=True)
    return calibration.profile(
        inv.hardware, replace(route.plan, batch=effective.handoff),
        replace(inv.environment, algorithm=version), inv.load,
    )


@dataclass(frozen=True)
class Menu:
    candidates: tuple[Candidate, ...]
    rejected: tuple[tuple[int, str], ...]

    @property
    def profiles(self) -> tuple[Profile, ...]:
        return tuple(c.profile for c in self.candidates)


def eligible(
    schedule: Schedule, inv: Inventory, pool: LeasePool, now_ns: int, *,
    skip: Ticket | None = None,
) -> Menu:
    pool.check()
    if (len(inv.sizes) != inv.load.books or sum(inv.sizes) != inv.load.pages
            or min(inv.sizes) < 1 or len(inv.alternatives) >= 64
            or len(dict(inv.reservations)) != len(inv.reservations)):
        raise ValueError("调度工作量、预算或候选数不符")
    rejected: list[tuple[int, str]] = []
    candidates: dict[str, Candidate] = {}
    # 本执行入口只控制 Actions。分组或标签本身不能改变流水的实际先后关系。
    seen: set[Actions] = set()
    for index, route in enumerate((inv.safe, *inv.alternatives)):
        reason = _admission(inv, route, pool, skip, now_ns) or _limits(inv, route)
        actions = _actions(schedule, inv, route)
        if reason or actions is None:
            rejected.append((index, reason or "manual_constraint"))
            continue
        effective = actions
        if actions.handoff and actions.handoff >= max(inv.sizes):
            effective = replace(actions, handoff=None)
        if effective in seen:
            rejected.append((index, "same_execution"))
            continue
        seen.add(effective)
        profile = _fingerprint(inv, route, effective)
        candidates[profile.key] = Candidate(
            route, actions, profile, _spare(inv, route.plan),
        )
    return Menu(tuple(candidates.values()), tuple(rejected))


def _quality(scores: list[Score], safe: Score | None) -> list[Score]:
    first = min(s.first for s in scores)
    total = min(s.total for s in scores)
    return [s for s in scores if (safe is None or s.within(safe))
            and s.first * 10 <= first * 11 and s.total * 95 <= total * 100]


def _fallback(inv: Inventory, menu: Menu) -> Candidate | None:
    for candidate in menu.candidates:
        if candidate.route is inv.safe:
            return candidate
    # 只剩人工明确指定的执行时不依赖顺序。安全项因资源或授权失效不适用。
    if (0, "manual_constraint") in menu.rejected and len(menu.candidates) == 1:
        return menu.candidates[0]
    return None


def choose(
    schedule: Schedule, inv: Inventory, menu: Menu, evidence: Frozen,
) -> Decision:
    scores: list[Score] = []
    pending: list[tuple[str, str]] = []
    by_key = {c.key: c for c in menu.candidates}
    for item in menu.candidates:
        result = evidence.lookup(item.profile)
        if result.status != "ready" or result.estimate is None:
            pending.append((item.key, result.status))
            continue
        scores.append(Score.measured(item, result.estimate))

    def decision(winner: Candidate | None, reason: str) -> Decision:
        return Decision(winner, reason, evidence.version, menu.rejected,
                        tuple(pending), tuple(scores))

    if not by_key:
        return decision(None, "no_feasible_route")
    safe = _fallback(inv, menu)
    baseline = next((s for s in scores if safe and s.key == safe.key), None)
    if not scores and not safe:
        return decision(None, "no_verified_fallback")
    if safe and baseline is None:
        return decision(safe, "only_feasible" if len(by_key) == 1 else "uncalibrated")
    eligible_scores = [s for s in scores if s.wait_tail <= inv.max_wait_us]
    if not eligible_scores:
        return decision(None, "wait_budget")
    if len(by_key) == 1:
        return decision(by_key[eligible_scores[0].key], "only_feasible")
    qualified = _quality(eligible_scores, baseline)
    if not qualified:
        fallback = safe if baseline in eligible_scores else None
        return decision(fallback, "target_conflict")
    selected = _rank(qualified, schedule.objective == "interactive", inv.current)
    return decision(by_key[selected.key], "measured_subset" if pending else "measured")


def _rank(scores: list[Score], interactive: bool, current: str | None) -> Score:
    def cost(s: Score) -> float:
        return s.first if interactive else s.total

    best = min(map(cost, scores))
    band = [s for s in scores if cost(s) * 100 <= best * 102]
    return min(band, key=lambda s: (
        s.key != current, s.switches, -s.spare_mib, s.key,
    ))


def digest(inv: Inventory) -> str:
    """仅散列静态环境与匿名规模，不含输入内容、端点或文件标识。"""
    raw = json.dumps((asdict(inv.environment), inv.load.model_dump(), inv.sizes),
                     sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()
