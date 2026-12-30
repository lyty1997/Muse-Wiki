# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""预标有限回放与单变量错误。时间和设备均为伪造输入，不能据此签署实卡放行。"""

from __future__ import annotations

from typing import Literal

import pytest

from .inputs import expected_digest
from .protocol import (
    VERSION, Cell, Delivery, Report, Trial, Work, matrix, protocol_digest,
)


def _task(work: Work, strategy: str, cpu: bool) -> Delivery:
    n = work.pages
    start = work.offset_ms
    cancelled = work.cancelled
    cold = list(work.cold)
    pages = [] if cancelled else list(range(1, n + 1))
    hits = [p for p in pages if p not in cold]
    size = {"page": 1, "four": 4}.get(strategy, n)
    batches = [min(n - k, size) for k in range(0, len(pages), size)]
    device: Literal["gpu", "cpu"] = "cpu" if cpu else "gpu"
    return Delivery(
        name=work.name, accepted=start, wait=50, bound=True, current=not cancelled,
        authorized=True, released=True, quality=True, cancelled=cancelled,
        refinement_checked=work.refine,
        refine_calls=int(work.refine and bool(cold)),
        segment_hits=int(work.refine and not cold),
        final_hits=int(work.refine and not cold),
        handoff=None if cancelled else start + 100,
        last_prepared=None if cancelled else start + (100 if size >= n else 900),
        first_call=start + 200 if cold else None,
        internal=None if cancelled else start + 500,
        verified=None if cancelled else start + 1200,
        first_read=None if cancelled else start + 1300,
        last_read=None if cancelled else start + 1300,
        pp=cold, guard=cold, vl=cold, pp_hits=hits, vl_hits=hits,
        delivered=pages, audited=pages, batches=batches,
        selected=device, actual=device if cold else "none",
        primary="gpu" if cold else "none",
    )


def _run(cell: Cell, strategy: str, turn: int) -> Trial:
    inject = cell.name == "M6"
    cpu = cell.name == "Q7-" or strategy == "cpu"
    free = {"Q7-": 4095, "Q7+": 4096}.get(cell.name, 7100)
    return Trial(
        strategy=strategy, plan=strategy, turn=turn,
        inputs=expected_digest(cell.name), environment="test", physical=True,
        isolated=True, minimum_free_mib=3200, admission_free_mib=free,
        minimum_ram_mib=64000, scratch_mib=1024, valid_samples=True,
        unexpected_failures=0, queued_prewarm=inject,
        gaps=[1, 2, 3] if inject else [], recovered_retries=int(inject),
        tasks=[_task(w, strategy, cpu) for w in cell.tasks],
    )


def _make(case: str) -> Report:
    cell = matrix()[case]
    return Report(
        version=VERSION, digest=protocol_digest(), case=case,
        runs=[
            _run(cell, strategy, i) for i in range(1, 4) for strategy in cell.order(i)
        ],
    )


@pytest.mark.parametrize("case", list(matrix()))
def test_injected_whole_matrix(case: str) -> None:
    assert _make(case).judge() == ("PASS", [])


@pytest.mark.parametrize(("key", "value"), [
    ("gaps", [1, 2]), ("recovered_retries", 0), ("queued_prewarm", False),
])
def test_required_injection(key: str, value: object) -> None:
    replay = _make("M6")
    setattr(replay.runs[0], key, value)
    assert replay.judge()[0] == "FAIL"


def test_partial_and_full_hits() -> None:
    replay = _make("Q6")
    replay.runs[0].tasks[0].pp = [50]
    assert replay.judge()[0] == "FAIL"
    for key, value in [("segment_hits", 0), ("final_hits", 0), ("refine_calls", 1)]:
        replay = _make("M1")
        setattr(replay.runs[0].tasks[-1], key, value)
        assert replay.judge()[0] == "FAIL"


def test_premature_and_fictitious_handoffs() -> None:
    replay = _make("Q2")
    replay.runs[1].tasks[0].last_prepared = 200
    assert replay.judge()[0] == "FAIL"
    replay = _make("Q1")
    replay.runs.reverse()
    assert replay.judge()[0] == "PENDING"


def test_no_execution_or_hidden_cancellation() -> None:
    replay = _make("M6")
    replay.runs[0].tasks[1].vl_hits = [1]
    assert replay.judge()[0] == "FAIL"
    replay = _make("M6")
    replay.runs[0].tasks[1].current = True
    assert replay.judge()[0] == "FAIL"
    replay = _make("M4")
    replay.runs[0].tasks[0].accepted = 0
    assert replay.judge()[0] == "FAIL"
