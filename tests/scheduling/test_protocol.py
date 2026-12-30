# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""先固定独立预期，再以错误执行、漏做和测量失真验证 B 判据。"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import pytest
from pydantic import ValidationError

from .events import check_books
from .inputs import FROZEN, expected_digest, sources
from .photos import scene
from .protocol import (
    PHOTOS, VERSION, Delivery, Report, Trial, distribution, matrix, protocol_digest,
)


def _row(strategy: str, i: int) -> Trial:
    # 独立写出二页冷册的期望轨迹，不依赖受测候选的推理和部署判断。
    device: Literal["cpu", "gpu"] = "cpu" if strategy == "cpu" else "gpu"
    batches = [1, 1] if strategy == "page" else [2]
    task = Delivery(
        name="book", accepted=0, wait=40, first_call=300,
        internal=400, verified=980, first_read=1000, last_read=1000,
        pp=[1, 2], guard=[1, 2], vl=[1, 2], pp_hits=[], vl_hits=[],
        audited=[1, 2], delivered=[1, 2], bound=True, current=True,
        quality=True, authorized=True, released=True, cancelled=False,
        refinement_checked=False, batches=batches, handoff=200,
        last_prepared=210 if strategy == "page" else 200,
        selected=device, actual=device, primary="gpu",
    )
    return Trial(
        strategy=strategy, plan=f"{device}/{max(batches)}", turn=i, tasks=[task],
        inputs=expected_digest("Q0"), environment="卡一", minimum_free_mib=3800,
        admission_free_mib=5000, minimum_ram_mib=45000, scratch_mib=100,
        valid_samples=True, physical=True, isolated=True, unexpected_failures=0,
    )


def _group() -> Report:
    return Report(
        version=VERSION, digest=protocol_digest(), case="Q0",
        runs=[_row(kind, i) for i in range(1, 4) for kind in matrix()["Q0"].order(i)],
    )


def test_versioned_matrix() -> None:
    cells = matrix()
    assert len(PHOTOS) == 11
    assert len(cells) == 26
    assert sum(len(cells[name].strategies) for name in PHOTOS) == 50
    assert cells["Q3"].tasks[0].pages == cells["Q4"].tasks[0].pages == 100
    assert cells["Q4"].tasks[0].mp == 48
    assert cells["Q5"].tasks[0].cold == ()
    assert cells["Q6"].tasks[0].cold == (51,)
    assert [j.offset_ms for j in cells["M4"].tasks] == [3000, 2000, 1000, 0]
    assert [j.offset_ms for j in cells["Q8b"].tasks] == [2000, 1000, 0]
    assert [j.name for j in cells["M6"].tasks if j.cancelled] == ["B"]
    assert cells["M1"].tasks[-1].cold == ()
    assert cells["M5"].tasks[0].cold == (11,)
    for case, cell in cells.items():
        assert len(sources(case)) == len(cell.tasks)
        assert expected_digest(case) != FROZEN["calibrate-5"]
        assert "calibrate-5" not in sources(case)
    assert _group().judge() == ("PASS", [])


@pytest.mark.parametrize("key", ["pp", "guard", "vl", "audited", "delivered"])
def test_missing_or_reordered_work(key: str) -> None:
    for corrupt in ([1], [2, 1], [2, 2]):
        group = _group()
        setattr(group.runs[0].tasks[0], key, corrupt)
        assert group.judge()[0] == "FAIL"


@pytest.mark.parametrize("key", ["released", "authorized", "quality", "current"])
def test_correctness_precedes_speed(key: str) -> None:
    group = _group()
    setattr(group.runs[0].tasks[0], key, False)
    group.runs.pop()
    assert group.judge()[0] == "FAIL"


def test_cached_and_premature_delivery() -> None:
    group = _group()
    one = group.runs[0].tasks[0]
    one.first_read = 400
    assert group.judge()[0] == "FAIL"
    one.first_read = 1000
    one.first_call = None
    assert group.judge()[0] == "FAIL"
    with pytest.raises(ValueError, match="漏页"):
        one.validate_work(matrix()["Q1"].tasks[0])
    one.pp = one.vl = one.guard = []
    one.pp_hits = one.vl_hits = [1, 2]
    with pytest.raises(ValueError, match="虚报"):
        one.validate_work(matrix()["Q1"].tasks[0])
    one.primary = one.actual = "none"
    one.validate_work(matrix()["Q1"].tasks[0])


def test_fail_on_slow_group_or_individual_tail() -> None:
    group = _group()
    auto = [r.tasks[0] for r in group.runs if r.strategy == "auto"]
    auto[-1].last_read = 1101
    assert group.judge()[0] == "FAIL"
    auto[-1].last_read = 1000
    auto[-1].wait = 168
    assert group.judge()[0] == "PENDING"
    for task in auto:
        task.wait = 168
    assert group.judge()[0] == "FAIL"
    for task in auto:
        task.wait = 40
        task.last_read = 1060
    assert group.judge()[0] == "FAIL"
    assert distribution([400, 410, 900]).noisy


def test_unverified_and_duplicate_plans() -> None:
    group = _group()
    group.runs[0].physical = False
    assert group.judge()[0] == "PENDING"
    group.runs[0].physical = True
    group.runs[1].tasks[0].bound = False
    assert group.judge()[0] == "PENDING"
    group.runs[1].tasks[0].bound = True
    for row in group.runs:
        row.plan = "重复"
    assert group.judge()[0] == "PENDING"
    group.runs.append(group.runs[0])
    assert group.judge()[0] == "FAIL"


def test_no_extra_fields_in_records(tmp_path: Path) -> None:
    path = tmp_path / "record.json"
    group = _group()
    path.write_text(group.model_dump_json())
    assert Report.model_validate_json(path.read_bytes()).judge()[0] == "PASS"
    with pytest.raises(ValidationError):
        Report.model_validate(dict(group.model_dump(), content="禁止记录"))


def test_inputs_grouped_by_source_and_changed_once() -> None:
    low = [scene("measure", i, 12) for i in range(1, 101)]
    high = [scene("measure", i, 48) for i in range(1, 101)]
    assert [p.lines for p in low] == [p.lines for p in high]
    assert len({p.lines for p in low}) == 100
    assert all(scene("calibrate", p.number, 12).lines != p.lines for p in low)
    assert high[50].lines != scene("measure", 51, 48, changed=True).lines
    assert high[4].manual == (208, 160, 7792, 5840)
    assert all(
        tuple((2 * x, 2 * y) for x, y in p.quad) == q.quad
        for p, q in zip(low, high, strict=True)
    )


def test_guard_resources_and_injection() -> None:
    for field, value in (
        ("minimum_free_mib", 511), ("minimum_ram_mib", 32767),
        ("scratch_mib", 16385), ("admission_free_mib", 4095),
        ("unexpected_failures", 1), ("gaps", [1]), ("queued_prewarm", True),
        ("inputs", expected_digest("Q6")),
    ):
        group = _group()
        setattr(group.runs[0], field, value)
        assert group.judge()[0] == "FAIL"
    group = _group()
    group.runs[0].admission_free_mib = 4096
    assert group.judge()[0] == "PASS"
    group.runs[0].admission_free_mib = None
    assert group.judge()[0] == "PENDING"


def test_only_repeat_a_whole_noisy_cell() -> None:
    report = _group()
    for i in range(4, 7):
        report.runs.extend(_row(kind, i) for kind in matrix()["Q0"].order(i))
    assert report.judge()[0] == "FAIL"
    report.runs[0].tasks[0].last_read = 1600
    assert report.judge()[0] == "PENDING"
    report.runs.pop()
    assert report.judge()[0] == "PENDING"


def test_independent_overlap_rejects_blocking_and_fictitious_samples() -> None:
    times = {"requestA": 1.0, "resume": 5.0, "doneA": 6.0, "createB": 1.0, "ocrB": 2.0}
    counts = {"ocrB": 2, "requestA": 1, "sampleA": 1, "hitB": 1}
    check_books(times, counts, requests=(1, 0), hits=1, suspended=True)
    for t, n in (
        ({"ocrB": 6.0}, {}), ({}, {"wait": 1}), ({}, {"timeout": 1}),
        ({}, {"ocrB": 0}), ({}, {"sampleB": 1}), ({}, {"hitB": 0}),
    ):
        with pytest.raises(ValueError, match="串行|阻塞|执行|样本|复用"):
            check_books(times | t, counts | n, requests=(1, 0), hits=1, suspended=True)
