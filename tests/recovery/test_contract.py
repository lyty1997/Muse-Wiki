# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""错误对照必须能让错误实现被检出。"""

from dataclasses import replace

import pytest

from .bench import summary
from .check_photos import check_values
from .photos import COUNTS, readings
from .samples import Inference, changes


def test_refusal_and_invalid_acceptance_are_separate() -> None:
    cases = {c.name: c for c in changes()}
    legal, illegal = cases["heading"], cases["unit"]
    assert legal.classify(legal.source) == "rejected_valid"
    assert illegal.classify(illegal.reply) == "accepted_invalid"
    assert legal.classify(legal.reply) == illegal.classify(illegal.source) == "correct"


def test_speed_requires_work_and_current_evidence() -> None:
    pages = ("one", "two")
    current = ("one", "changed")
    order = (0, 1)
    cold = Inference(pages, order, order, order, pages)
    cold.verify(expected=pages, pre=order, vl=order)
    hot = replace(cold, preprocessed=(), recognized=())
    hot.verify(expected=pages, pre=(), vl=())
    with pytest.raises(AssertionError):
        hot.verify(expected=pages, pre=order, vl=order)
    with pytest.raises(AssertionError):
        replace(hot, verified=()).verify(expected=pages, pre=(), vl=())
    with pytest.raises(AssertionError):
        replace(cold, inputs=current, preprocessed=(1,), recognized=(1,)).verify(
            expected=current, pre=(1,), vl=(1,),
        )


def test_report_keeps_slow_repetitions() -> None:
    times = [100.0, *[float(i) for i in range(8)]]
    result = summary(times)
    assert result["samples_ms"] == times
    assert result["p50_ms"] == 4
    assert result["p95_ms"] == 100
    assert result["noisy"]


def test_photo_rows_reject_loss_reordering_and_unit_edits() -> None:
    rows = [line for i, count in enumerate(COUNTS, 1) for line in readings(i, count)]
    valid = "\n".join(rows)
    check_values(valid)
    for bad in (
        valid.replace("mV", "V", 1), "\n".join(reversed(rows)),
        "\n".join(rows[1:]), valid + rows[0],
    ):
        with pytest.raises(AssertionError):
            check_values(bad)
