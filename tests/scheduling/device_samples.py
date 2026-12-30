# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""在独占实测窗口复算区间与卡级采样覆盖，不以显存占用代替模型调用。"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

Interval = tuple[float, float]


def _check(start: float, end: float) -> None:
    if not math.isfinite(start) or not math.isfinite(end) or end < start:
        raise ValueError("同一单调时钟的区间无效")


@dataclass(frozen=True)
class Durations:
    covered: float
    concurrent: float
    unknown: float


def durations(window: Interval, intervals: Iterable[Interval]) -> Durations:
    """半开区间只累计一次。并发三路的同一秒也只报告一秒交叠。"""
    left, right = window
    _check(left, right)
    edges: list[tuple[float, int]] = []
    for start, end in intervals:
        _check(start, end)
        begin, stop = max(start, left), min(end, right)
        if begin < stop:
            edges.extend(((begin, 1), (stop, -1)))
    active = 0
    last = left
    covered = overlap = 0.0
    for t, delta in sorted(edges):
        if active > 0:
            covered += t - last
        if active > 1:
            overlap += t - last
        active += delta
        last = t
    return Durations(covered, overlap, max(0.0, right - left - covered))


@dataclass(frozen=True)
class Sample:
    time: float
    utilization: int | None
    board: int
    # 程序启动时刻和 PID 共同映射到本轮匿名代次。None 表示归属无法核实。
    owners: frozenset[int] | None


@dataclass(frozen=True)
class SampleReport:
    count: int
    max_step: float | None
    gap_seconds: float
    ambiguous_seconds: float
    zero_seconds: float
    active_seconds: float
    kernel_seconds: None = None


def coverage(
    window: Interval, samples: Sequence[Sample], board: int,
    generations: frozenset[int],
) -> SampleReport:
    """只在两个观测点都能归于同一独占窗口时统计；任何混用不向进程分摊。"""
    start, stop = window
    _check(start, stop)
    for row in samples:
        if not math.isfinite(row.time):
            raise ValueError("采样时刻无效")
        if row.utilization is not None and not 0 <= row.utilization <= 100:
            raise ValueError("利用率无效")
    points = [s for s in samples if start <= s.time <= stop and s.board == board]
    maximum: float | None = None
    active = ambiguous = zero = 0.0
    for a, b in zip(points, points[1:], strict=False):
        if a.time >= b.time:
            raise ValueError("同设备的采样时刻不递增")
        delta = b.time - a.time
        maximum = delta if maximum is None else max(maximum, delta)
        if delta > 0.5 or a.utilization is None or b.utilization is None:
            continue
        if (not a.owners or not b.owners or a.owners != b.owners
                or not a.owners.issubset(generations)):
            ambiguous += delta
        elif a.utilization == 0:
            zero += delta
        else:
            active += delta
    gap = max(0.0, stop - start - active - zero - ambiguous)
    return SampleReport(len(points), maximum, gap, ambiguous, zero, active)
