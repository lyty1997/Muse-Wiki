# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""用手算墙钟、独立来源、受控窗口和原子写入故障验证成本证据。"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from docrestore.pipeline.calibration import (
    CALIBRATION_GROUP,
    Calibration,
    Machine,
    Origin,
    Outcome,
    Profile,
    profile,
)
from docrestore.pipeline.calibration_window import Trial, Windows
from docrestore.pipeline.cost_timing import Cost, Delivery, Load, measure
from docrestore.pipeline.profiler import MemoryProfiler, StageEvent
from docrestore.pipeline.resources import Plan, Stage
from docrestore.pipeline.scheduler import PipelineScheduler
from tests.pipeline.test_scheduler_feasibility import _GPU, _hardware, _step
from tests.scheduling.inputs import FROZEN

_MACHINE = Machine("test-host", "test-driver", "service-v1", "fixed-quality")
_LOAD = Load(books=1, pages=5, pixels=60000000, source_bytes=13591,
             resident="ocr", transforms=(2, 1, 1, 1), mode="photo")
_ARRIVAL = Delivery(31, 38, 41, 512, 3124, True)


def _profile(batch: int | None = None, load: Load = _LOAD) -> Profile:
    layers = ((_step(),), (_step(Stage.GUARD),), (_step(Stage.PRIMARY),))
    return profile(_hardware(), Plan("first", layers, batch), _MACHINE, load)


def _event(name: str, start: float, end: float, **attrs: object) -> StageEvent:
    return StageEvent("photo." + name, start, end - start, 0, attrs)


def _trace(*, warm: bool = False, cpu: bool = False) -> list[StageEvent]:
    # [31,35) 两个嵌套等待，CPU 真做事 [32,34)，I/O [33,35)。
    # 模型依次在 [35,36) [36,37) [37,38)，复核 [38,40)，未归属一秒。
    result = [
        _event("lease_wait", 31, 35), _event("gpu_wait", 32, 34),
        _event("decode", 32, 34), _event("png_write", 33, 35),
        _event("audit", 38, 40, book=1),
        _event("balance", 40, 40, complete=1, pages=5, book=1,
               layout_hits=5 if warm else 0,
               primary_hits=5 if warm else 0),
        _event("selection", 31, 31, reason="explicit_cpu" if cpu else "auto_gpu"),
    ]
    for index, model in enumerate(("pp", "guard", "primary_predict")):
        gpu = "CPU" if cpu and index < 2 else "GPU-1"
        for page in range(5):
            start = 35 + index + page / 5
            if warm:
                if index != 1:
                    hit = "primary_hit" if index == 2 else "layout_hit"
                    result.append(_event(hit, start, start, book=1, page=page + 1))
                continue
            result.append(_event(
                model, start, start + 0.2, executor=gpu, selected=gpu,
                worker=1, book=1, page=page + 1, attempt=1,
            ))
    return result


def _cost(seconds: int = 10, queue: int = 0) -> Cost:
    events = _trace()
    if queue:
        events.append(_event("canvas_wait", 41, 41 + queue))
    timing = replace(_ARRIVAL, last=31 + seconds + queue)
    return measure(timing, _LOAD, events)


def _record(
    c: Calibration, n: int, *, candidate: Profile | None = None, seconds: int = 10,
    queue: int = 0, outcome: Outcome = "ok", origin: Origin = "passive",
) -> None:
    assert c.record(
        candidate or _profile(), event=f"{n:032x}", at=n, outcome=outcome,
        cost=_cost(seconds, queue) if outcome == "ok" else None, origin=origin,
        source_group=CALIBRATION_GROUP if origin == "synthetic" else None,
    )


def test_same_wall_with_different_cause_and_overlap() -> None:
    cost = _cost()
    assert (cost.first_us, cost.total_us) == (7_000_000, 10_000_000)
    assert (cost.wait_only_us, cost.overlap_us) == (1_000_000, 3_000_000)
    assert cost.phases["wait"] == 4_000_000
    assert cost.unknown_us == 1_000_000
    assert cost.calls_minute("pp") == 300
    assert cost.calls_minute("vl") == 300
    assert cost.calls_minute("llm") is None
    assert (cost.cpu_peak_mib, cost.gpu_peak_mib) == (512, 3124)
    warm = _LOAD.model_copy(update={"layout_hits": 5, "main_hits": 5})
    hit = measure(_ARRIVAL, warm, _trace(warm=True))
    assert hit.total_us == cost.total_us
    assert hit.calls_minute("vl") is None
    assert hit.calls == {}
    assert hit.unknown_us == 4_000_000
    with pytest.raises(ValueError, match="缺项"):
        measure(_ARRIVAL, _LOAD, _trace(warm=True))


@pytest.mark.parametrize("fault", [
    "missing", "device", "moved", "invalid", "copied", "partial", "clock", "unread",
])
def test_bad_intervals_are_not_zeros(fault: str) -> None:
    events = _trace()
    if fault == "missing":
        events.pop()
    elif fault == "device":
        events[-1].attrs.pop("executor")
    elif fault == "moved":
        events[-1].attrs["executor"] = "CPU"
    elif fault == "invalid":
        events.append(_event("primary_unknown", 31, 31))
    elif fault == "copied":
        events.append(events[0])
    elif fault == "partial":
        events[5].attrs["complete"] = 0
    elif fault == "clock":
        events[-1].duration_s = -1
    with pytest.raises(ValueError, match="区间|缺少|未核实|缺项"):
        measure(replace(_ARRIVAL, verified=fault != "unread"), _LOAD, events)


def test_binding_hardware_and_size_not_name_or_free_memory() -> None:
    base = _profile()
    plan = Plan("second", ((_step(),), (_step(Stage.GUARD),), (_step(Stage.PRIMARY),)))
    same = profile(_hardware(free=7799), plan, _MACHINE, _LOAD)
    assert same == base
    assert _profile(batch=2) != base
    for config in (
        replace(_GPU, model="other"), replace(_GPU, devices=(1,)),
        replace(_GPU, slots=1), replace(_GPU, context=2000),
        replace(_GPU, threads=2), replace(_GPU, offload=0),
        replace(_GPU, runtime="old"),
    ):
        other = Plan("second", ((_step(Stage.LAYOUT, config),), *plan.groups[1:]))
        assert profile(_hardware(), other, _MACHINE, _LOAD) != base
    for machine in (
        replace(_MACHINE, hardware="host2"), replace(_MACHINE, driver="build2"),
        replace(_MACHINE, versions="next"), replace(_MACHINE, algorithm="critical"),
    ):
        assert profile(_hardware(), plan, machine, _LOAD) != base
    for field, value in (
        ("source_bytes", 40112), ("pixels", 240000000),
        ("transforms", (1, 2, 1, 1)), ("layout_hits", 2), ("main_hits", 3),
        ("resident", "cold"), ("fallback", "memory_low"),
    ):
        assert _profile(load=_LOAD.model_copy(update={field: value})) != base
    hw = replace(_hardware(), allowed=(0, 1))
    assert profile(hw, plan, _MACHINE, _LOAD) != base


def test_freeze_partition_expiry_and_short_vs_long_drift() -> None:
    c = PipelineScheduler().calibration
    k = _profile()
    for i in range(2):
        _record(c, i)
    _record(c, 2, origin="synthetic")
    assert c.freeze([k], 2).lookup(k).status == "partial"
    _record(c, 3)
    frozen = c.freeze([k], 3)
    cost = frozen.lookup(k).estimate
    assert cost is not None
    assert cost.pages_min == 30
    assert cost.books_hour == 360
    assert cost.vram_mib == 3124
    assert cost.samples == 3
    assert (cost.begin_s, cost.end_s) == (0, 3)
    for i in (4, 5, 6):
        _record(c, i, queue=3)
    assert c.freeze([k], 6).lookup(k).status == "ready"
    for i in (7, 8, 9):
        _record(c, i, seconds=15)
    assert c.freeze([k], 9).lookup(k).status == "expired"
    assert frozen.lookup(k).status == "ready"
    for i in (10, 11, 12):
        _record(c, i, seconds=15)
    assert c.freeze([k], 12).lookup(k).status == "ready"
    assert c.freeze([k], 30 * 86400 + 12).lookup(k).status == "expired"
    assert c.freeze([k], 12).version != frozen.version


@pytest.mark.parametrize("failure", ["unknown", "failure", "noise", "cancel"])
def test_failures_do_not_shortcut_costs(failure: str) -> None:
    c = Calibration()
    p = _profile()
    if failure == "unknown":
        assert c.freeze([p], 0).lookup(p).estimate is None
        return
    for n in range(3):
        _record(c, n)
    outcome: Outcome = "failed" if failure == "failure" else (
        "cancelled" if failure == "cancel" else "ok"
    )
    _record(c, 3, seconds=20, outcome=outcome)
    result = c.freeze([p], 3).lookup(p)
    if failure == "cancel":
        assert result.samples == 3
        assert result.errors == 1
    elif failure == "failure":
        assert result.status == "failed"
    else:
        assert result.status == "noisy"


def test_private_acceptance_and_probe_cannot_enter_costs(tmp_path: Path) -> None:
    c = Calibration()
    p = _profile()
    assert FROZEN["calibrate-5"] == CALIBRATION_GROUP
    for marker in (None, "measure", FROZEN["measure-50"], FROZEN["anchor"]):
        with pytest.raises(ValueError, match="独立校准"):
            c.record(p, event="a" * 32, at=1, origin="synthetic",
                     source_group=marker, outcome="ok", cost=_cost())
    assert c.observe(
        p, event="b" * 32, at=2, outcome="ok", origin="passive", profiler=Mock(),
        delivery=_ARRIVAL, private=True,
    ) is None
    assert c.freeze([p], 3).lookup(p).status == "unknown"
    profiler = MemoryProfiler()
    for event in _trace():
        profiler.record_interval(
            event.name, event.start_ts, event.duration_s,
            path="/private/synthetic-name", **event.attrs,
        )
    for n in range(3):
        assert c.observe(
            p, event=f"{n:032x}", at=n, outcome="ok", origin="passive",
            delivery=_ARRIVAL, profiler=profiler,
        ) == "ok"
    with pytest.raises(ValueError, match="重复"):
        _record(c, 2)
    file = tmp_path / "receipts"
    c.save(file)
    assert (file.stat().st_mode & 0o777) == 0o600
    assert not any(value in file.read_text() for value in (
        "/private", "synthetic-name", "test-driver", "weights1", "00000000:01", "GPU-1",
    ))
    assert Calibration.read(file, 2).freeze([p], 2) == c.freeze([p], 2)
    assert Calibration.read(file, 1).reason == "invalid"


def test_storage_rotation_corruption_and_interruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "pending"
    c = Calibration.read(path, 0)
    assert not path.exists()
    for i in range(36):
        _record(c, i)
    c.save(path)
    raw = path.read_text()
    assert len(json.loads(raw)["rows"]) == 24
    _record(c, 42, outcome="cancelled")
    monkeypatch.setattr(os, "replace", Mock(side_effect=OSError("interrupted")))
    with pytest.raises(OSError, match="interrupted"):
        c.save(path)
    assert path.read_text() == raw
    assert list(tmp_path.iterdir()) == [path]
    for invalid in (
        raw[:-3], raw.replace("K1", "K0"), raw.replace("10000000", "-100"),
        raw.replace("10000000", "7000000"), "a" * 2_100_000,
    ):
        path.write_text(invalid)
        assert Calibration.read(path, 200).reason == "invalid"
    with pytest.raises(ValidationError):
        c.record(_profile(), at=100, origin="passive", outcome="failed",
                 event="d" * 32, cost=_cost())


def test_three_windows_coverage_interruption_and_release() -> None:
    c = Calibration()
    known, first, second = _profile(), _profile(1), _profile(4)
    for n in range(3):
        _record(c, n)
    trials = [Trial(p, 1, 30) for p in (known, first, second, first)]
    work = Windows(trials)
    frozen = c.freeze([known, first, second], 3)
    assert work.state(known, frozen, authorized=False) == "ready"
    assert work.state(first, frozen, authorized=False) == "authorization"
    assert not work.open(1, authorized=False, idle=True)
    assert not work.open(2, authorized=True, idle=False)
    assert work.take(frozen, 3, authorized=True, idle=True) is None
    assert work.open(4, authorized=True, idle=True)
    attempt = work.take(frozen, 5, authorized=True, idle=True)
    assert attempt is not None
    assert attempt.trial.profile == first
    assert work.state(first, frozen, authorized=True) == "measuring"
    assert work.cursor == second.key
    work.finish(attempt, "interrupted", 7)
    assert work.take(frozen, 7, authorized=True, idle=True) is None
    assert work.open(8, authorized=True, idle=True)
    for index, p in enumerate((second, first)):
        action = work.take(frozen, 8 + index, authorized=True, idle=True)
        assert action is not None
        assert action.trial.profile == p
        work.finish(action, "ok", 9 + index)
        _record(c, index + 3, candidate=p, origin="synthetic")
    assert work.take(frozen, 10, authorized=True, idle=True) is None
    assert work.take(frozen, 11, authorized=True, idle=False) is None
    assert work.open(20, authorized=True, idle=True)
    again = work.take(c.freeze([known, first, second], 20), 21,
                      authorized=True, idle=True)
    assert again is not None
    assert again.trial.profile == second
    with pytest.raises(ValueError, match="回执"):
        work.finish(attempt, "failed", 22)
    work.finish(again, "failed", 22)
    assert work.state(second, frozen, authorized=True) == "failed"
    assert work.take(frozen, 23, authorized=False, idle=True) is None
    assert not work.open(24, authorized=True, idle=True)
    assert work.state(first, frozen, authorized=True) == "budget"
    assert work.spent_s == 5


def test_window_deduplication_per_candidate_limits_and_timeout() -> None:
    candidates = [_profile(batch=i) for i in (1, 2, 3, 4)]
    trials = [Trial(item, 0, 5) for item in candidates]
    c = Calibration()
    frozen = c.freeze(candidates, 0)
    work = Windows([*trials, *trials])
    assert work.open(0, authorized=True, idle=True)
    order = []
    for i in range(9):
        action = work.take(frozen, i, authorized=True, idle=True)
        assert action is not None
        order.append(action.trial.profile)
        work.finish(action, "ok", i + 1)
    assert order == candidates[:3] * 3
    assert work.take(frozen, 9, authorized=True, idle=True) is None
    assert work.open(610, authorized=True, idle=True)
    extra = work.take(frozen, 610, authorized=True, idle=True)
    assert extra is not None
    assert extra.trial.profile == candidates[3]
    with pytest.raises(TimeoutError, match="超时"):
        work.finish(extra, "ok", 616)
    assert work.take(frozen, 617, authorized=True, idle=True) is None
    assert not work.open(622, authorized=True, idle=True)


def test_window_runtime_checks_and_no_extra_measurement_for_ready() -> None:
    c = Calibration()
    p = _profile()
    for n in range(3):
        _record(c, n)
    w = Windows([Trial(p, 0, 200)])
    assert w.open(0, authorized=True, idle=True)
    assert w.take(c.freeze([p], 5), 1, authorized=True, idle=True) is None
    stale = c.freeze([p], 31 * 86400)
    assert w.state(p, stale, authorized=True) == "stale"
    assert w.take(stale, 401, authorized=True, idle=True) is None
    assert w.open(601, authorized=True, idle=True)
    assert w.take(stale, 602, authorized=True, idle=True) is not None
    with pytest.raises(RuntimeError, match="尚未退出"):
        w.take(stale, 602, authorized=True, idle=True)
    with pytest.raises(ValueError, match="时钟"):
        w.take(stale, 0, authorized=True, idle=True)


@pytest.mark.parametrize("fault", ["wrong_backend", "duplicate_page", "rollover"])
def test_same_delivery_count_does_not_prove_measurement(fault: str) -> None:
    c = Calibration()
    p = _profile()
    if fault == "rollover":
        for n in range(4):
            _record(c, n)
        assert c.freeze([p], 2).lookup(p).estimate is None
        return
    events = _trace(cpu=fault == "wrong_backend")
    if fault == "duplicate_page":
        events[-1].attrs["page"] = events[-2].attrs["page"]
    profiler = MemoryProfiler()
    for event in events:
        profiler.record_interval(
            event.name, event.start_ts, event.duration_s, **event.attrs,
        )
    status = c.observe(
        p, event="a" * 32, at=4, outcome="ok", origin="passive",
        delivery=_ARRIVAL, profiler=profiler,
    )
    assert status == "missing"
    assert c.freeze([p], 5).lookup(p).estimate is None


def test_fallback_reason_and_disjoint_probe_acceptance() -> None:
    cpu = replace(_GPU, runtime="cpu", devices=(), offload=0)
    plan = Plan("cpu", (
        (_step(Stage.LAYOUT, cpu),), (_step(Stage.GUARD, cpu),),
        (_step(Stage.PRIMARY),),
    ))
    load = _LOAD.model_copy(update={"fallback": "memory_low"})
    candidate = profile(_hardware(), plan, _MACHINE, load)
    events = _trace(cpu=True)
    with pytest.raises(ValueError, match="缺项"):
        measure(_ARRIVAL, load, events, expected=candidate.placement)
    events[6].attrs["reason"] = "memory_low"
    profiler = MemoryProfiler()
    for event in events:
        profiler.record_interval(
            event.name, event.start_ts, event.duration_s, **event.attrs,
        )
    c = Calibration()
    for kind in ("acceptance", "probe"):
        assert c.observe(
            candidate, at=0, event="c" * 32,
            origin="acceptance" if kind == "acceptance" else "probe",
            outcome="ok", profiler=profiler, delivery=_ARRIVAL,
        ) is None
    assert c.reason == "empty"
    assert c.observe(
        candidate, at=1, event="c" * 32, origin="passive",
        outcome="ok", profiler=profiler, delivery=_ARRIVAL,
    ) == "ok"
    assert c.freeze([candidate], 2).lookup(candidate).samples == 1
    assert c.observe(
        candidate, at=2, event="d" * 32, origin="passive",
        outcome="ok", profiler=profiler, delivery=replace(_ARRIVAL, vram_mib=None),
    ) == "missing"
    assert c.freeze([candidate], 2).lookup(candidate).estimate is None


def test_window_must_not_spend_after_budget_or_without_matching_trial() -> None:
    p = _profile()
    c = Calibration()
    f = c.freeze([p], 0)
    window = Windows([Trial(p, 0, 600)])
    now = 0
    for _ in range(3):
        assert window.open(now, authorized=True, idle=True)
        sample = window.take(f, now, authorized=True, idle=True)
        assert sample is not None
        now += 600
        window.finish(sample, "ok", now)
    assert window.spent_s == 1800
    assert window.take(f, now, authorized=True, idle=True) is None
    assert not window.open(now, authorized=True, idle=True)
    with pytest.raises(ValueError, match="上限"):
        Windows([Trial(p, 3, 10)])
    with pytest.raises(ValueError, match="预算不一致"):
        Windows([Trial(p, 0, 10), Trial(p, 1, 10)])
