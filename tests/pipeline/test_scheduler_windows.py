# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later


"""校准窗口只能由受权执行器消费，等待与异常不会转化为成功。"""

from __future__ import annotations

import asyncio
import time

import pytest

from docrestore.pipeline.calibration import CALIBRATION_GROUP, Calibration
from docrestore.pipeline.calibration_window import (
    Attempt, Observation, Trial, Windows, run_window,
)
from docrestore.pipeline.profiler import MemoryProfiler
from docrestore.supervisor.base import ProcessTerminationError
from tests.pipeline.test_scheduler_calibration import _ARRIVAL, _profile, _trace
from tests.scheduling.inputs import FROZEN


def _sample(attempt: Attempt) -> Observation:
    profiler = MemoryProfiler()
    for event in _trace():
        profiler.record_interval(
            event.name, event.start_ts, event.duration_s, **event.attrs,
        )
    return Observation(attempt.trial.profile, _ARRIVAL, profiler)


async def test_authorized_window_only_measures_missing_and_stops_on_arrival() -> None:
    ledger = Calibration()
    profiles = (_profile(), _profile(1), _profile(4))
    runs: list[str] = []
    permission, idle = False, False

    async def execute(attempt: Attempt) -> Observation:
        runs.append(attempt.trial.profile.key)
        return _sample(attempt)

    async def measure(group: str = CALIBRATION_GROUP) -> int:
        window = Windows(Trial(p, 0, 10) for p in profiles)
        results = await run_window(
            window, ledger, profiles, source_group=group, authorized=lambda: permission,
            idle=lambda: idle, execute=execute,
        )
        return len(results)

    assert not await measure()
    permission = True
    assert not await measure()
    idle = True
    with pytest.raises(ValueError, match="校准"):
        await measure(FROZEN["measure-50"])
    assert not runs
    assert await measure() == 9
    assert runs[:3] == [p.key for p in profiles]
    assert not await measure()
    assert len(runs) == 9


@pytest.mark.parametrize("case", [
    "new_job", "revoked", "cancelled", "termination", "wrong_plan", "missing",
])
async def test_abort_window_on_incomplete_measurement(case: str) -> None:
    ledger = Calibration()
    p = _profile()
    window = Windows([Trial(p, 0, 2)])
    fired = 0

    async def act(attempt: Attempt) -> Observation:
        nonlocal fired
        fired += 1
        if case == "cancelled":
            raise asyncio.CancelledError
        if case == "termination":
            raise ProcessTerminationError(17)
        sample = _sample(attempt)
        if case == "wrong_plan":
            return Observation(_profile(4), _ARRIVAL, sample.profiler)
        if case == "missing":
            return Observation(p, _ARRIVAL, MemoryProfiler())
        return sample

    async def measure() -> None:
        await run_window(
            window, ledger, (p,), source_group=CALIBRATION_GROUP,
            authorized=lambda: case != "revoked" or not fired,
            idle=lambda: case != "new_job" or not fired, execute=act,
        )

    errors = {
        "cancelled": asyncio.CancelledError, "revoked": RuntimeError,
        "termination": ProcessTerminationError, "wrong_plan": ValueError,
    }
    if case in errors:
        with pytest.raises(errors[case]):
            await measure()
    else:
        await measure()
    assert fired == 1
    result = ledger.freeze([p], int(time.time())).lookup(p)
    assert result.samples == int(case == "new_job")
    assert result.estimate is None


async def test_undeclared_trial_cannot_invalidate_passive_evidence() -> None:
    profile = _profile()
    other = _profile(4)
    ledger = Calibration()
    window = Windows([Trial(other, 0, 10)])

    async def forbidden(attempt: Attempt) -> Observation:
        pytest.fail("未获准试验")

    with pytest.raises(ValueError, match="登记"):
        await run_window(
            window, ledger, (profile,), source_group=CALIBRATION_GROUP,
            authorized=lambda: True, idle=lambda: True, execute=forbidden,
        )
    assert ledger.freeze([other], int(time.time())).lookup(other).status == "unknown"
    assert window.spent_s == 0


async def test_current_owner_can_only_choose_after_verified_window() -> None:
    from docrestore.pipeline import selection
    from tests.pipeline.test_scheduler_selection import _goal, _photo, _pool

    goal = _goal()
    inventory = _photo()
    menu = selection.eligible(goal, inventory, _pool(), 101)
    profiles = menu.profiles
    ledger = Calibration()
    window = Windows(Trial(p, 0, 10) for p in profiles)

    def decide() -> selection.Decision:
        costs = ledger.freeze(profiles, int(time.time()))
        return selection.choose(goal, inventory, menu, costs)

    async def calibrated(attempt: Attempt) -> Observation:
        from dataclasses import replace

        ordered = (0.4, 0.9, 0.0)
        sample = _sample(attempt)
        adjustment = ordered[profiles.index(sample.actual)]
        return replace(sample, delivery=replace(
            sample.delivery, first=38 + adjustment, last=41 + adjustment,
        ))

    assert decide().reason == "uncalibrated"
    ready = await run_window(
        window, ledger, profiles, source_group=CALIBRATION_GROUP,
        authorized=lambda: True, idle=lambda: True, execute=calibrated,
    )
    assert [status for _, status in ready] == ["ok"] * 9
    decision = decide()
    assert decision.reason == "measured"
    assert decision.winner is not None
    assert decision.winner.actions.handoff == 4
    assert decision.ranked[2].total == 10_000_000
