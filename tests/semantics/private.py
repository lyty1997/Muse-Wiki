# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""有界私有缓存轨迹、固定回放和跨文稿隔离。仅使用合成输入及受控传输。"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

import pytest
from hypothesis import Phase, seed, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine, initialize, precondition, rule, run_state_machine_as_test,
)
from pydantic import TypeAdapter

from docrestore.llm.circuit_breaker import reset_all_breakers
from tests.conftest import install_canvas_stubs
from tests.pipeline.resume_cases import ResumeCase, crossed_failures, install_transport

from .resume import Action, Document, Seed

_SEED = 269_105
_STEPS = 6


def generated(budget: int) -> None:
    traces: list[tuple[str, ...]] = []
    prefixes: list[int] = []

    @seed(_SEED)
    class Session(RuleBasedStateMachine):
        """一条轨迹一个任务目录。命中、故障与恢复沿用同一份真实缓存。"""

        def __init__(self) -> None:
            super().__init__()
            self.folder = TemporaryDirectory()
            self.loop = asyncio.Runner()
            self.log: list[str] = []
            reset_all_breakers()

        @initialize(
            context=st.sampled_from(("none", "added", "split", "whole")),
            overlap=st.integers(0, 1), prediction=st.booleans(), repeated=st.booleans(),
            missing=st.booleans(), interrupted=st.booleans(),
        )
        def warm(
            self, context: Seed, overlap: int, *, prediction: bool, repeated: bool,
            missing: bool, interrupted: bool,
        ) -> None:
            self.log.append(json.dumps((
                context, overlap, prediction, repeated, missing, interrupted,
            )))
            case = ResumeCase(Path(self.folder.name), overlap, repeated, prediction)
            self.document = Document(case, context)
            self.loop.run(self.document.warm(missing=missing, interrupted=interrupted))

        @rule(action=st.sampled_from(("run", "outage")))
        def resume(self, action: Action) -> None:
            self.log.append(action)
            self.loop.run(self.document.step(action))

        @precondition(lambda self: self.document.slot == self.document.first)
        @rule(change=st.sampled_from(("remove", "invalidate", "replace")))
        def change(self, change: Action) -> None:
            self.resume(change)

        @precondition(lambda self: not self.document.slot
                      or self.document.slot == self.document.first)
        @rule()
        def interrupt(self) -> None:
            self.resume("interrupt")

        def teardown(self) -> None:
            try:
                self.loop.close()
            finally:
                self.folder.cleanup()
            # 生成器中途放弃一次选择时也会执行清理。前缀上已执行的业务断言
            # 仍然有效，另计开销，不把它当作生成完成的样本，也不吞掉异常。
            if sys.exception() is None:
                traces.append(tuple(self.log))
            else:
                prefixes.append(len(self.log))

    run_state_machine_as_test(Session, settings=settings(
        database=None, deadline=None, max_examples=budget, stateful_step_count=_STEPS,
        phases=(Phase.generate, Phase.shrink), report_multiple_bugs=False,
    ))
    assert len(traces) == budget
    assert all(1 <= len(t) <= _STEPS for t in traces)
    events = Counter(op for t in traces for op in t[1:])
    digest = sha256(json.dumps(traces).encode()).hexdigest()
    print("私有缓存状态机", _SEED, "轨迹", len(traces), "独立轨迹", len(set(traces)),
          "含预热操作", sum(map(len, traces)), "另有未完成前缀", len(prefixes),
          "含预热操作", sum(prefixes), dict(events), digest, flush=True)


@dataclass(frozen=True)
class Replay:
    context: Seed
    actions: tuple[Action, ...]
    overlap: int = 0
    prediction: bool = True
    repeated: bool = False
    missing: bool = False
    interrupted: bool = False


async def fixed() -> None:
    """有限预算之外强制执行每个边界。每一项包含一次预热及明确的后续操作。"""
    plan = [
        Replay("none", ("remove", "invalidate", "interrupt", "run", "run"),
               prediction=False),
        Replay("none", ("interrupt", "run", "run", "replace", "run"),
               overlap=1, repeated=True, missing=True, interrupted=True),
        Replay("split", ("run", "outage", "run"), overlap=1, missing=True),
        Replay("split", ("run", "invalidate", "run"), repeated=True),
        Replay("added", ("run", "outage", "run"), interrupted=True),
        Replay("whole", ("replace", "run"), repeated=True),
        # 种子 269105 在旧版缩减为预热后中断首段。再验证首次恢复。
        Replay("added", ("interrupt", "run"), prediction=False),
    ]
    steps = 0
    for replay in plan:
        with TemporaryDirectory() as folder:
            reset_all_breakers()
            doc = Document(ResumeCase(
                Path(folder), replay.overlap, replay.repeated, replay.prediction,
            ), replay.context)
            await doc.warm(missing=replay.missing, interrupted=replay.interrupted)
            for action in replay.actions:
                await doc.step(action)
            assert len(doc.receipts) == len(replay.actions) + 1
            steps += len(doc.receipts)
    crossed = 0
    for missing in (False, True):
        with TemporaryDirectory() as folder:
            reset_all_breakers()
            steps += await crossed_failures(
                Path(folder), missing=missing, third=missing,
            )
            crossed += 1
    assert len(plan) + crossed == 9
    assert steps == 40
    print("私有缓存固定回放", len(plan) + crossed, "轨迹，含预热操作", steps,
          flush=True)


async def sample(key: str) -> list[str]:
    """两稿同形姓名，一份可依据段命中确认保护，另一份必须正常补发与重试。"""
    assert key in ("A", "B")
    with TemporaryDirectory() as folder:
        known = key == "A"
        doc = Document(ResumeCase(
            Path(folder), int(known), repeated=not known, prediction=known,
            label=key.lower(),
        ), "split" if known else "none")
        await doc.warm()
        await doc.step("remove")
        await doc.step("run")
        return doc.receipts


def ordering() -> None:
    controls: dict[str, list[str]] = {}
    for key in "AB":
        result = subprocess.run(  # noqa: S603 — 同一检出的受控合成输入
            [sys.executable, "-m", "tests.semantics.private", key],
            check=True, stdout=subprocess.PIPE, timeout=120,
        )
        controls[key] = TypeAdapter(list[str]).validate_json(result.stdout)
        assert len(controls[key]) == 3
    assert controls["A"] != controls["B"]
    order = "ABBAABA"
    expected = [controls[key] for key in order]
    assert [asyncio.run(sample(key)) for key in order] == expected

    async def parallel() -> list[list[str]]:
        return await asyncio.gather(*(sample(key) for key in order[::-1]))

    assert asyncio.run(parallel()) == expected[::-1]
    workers = 5
    barrier = Barrier(workers, timeout=45)

    def concurrent(pair: tuple[int, str]) -> list[str]:
        index, key = pair
        if index < workers:
            barrier.wait()
        return asyncio.run(sample(key))

    with ThreadPoolExecutor(workers) as pool:
        assert list(pool.map(concurrent, enumerate(order[::-1]))) == expected[::-1]
    print("私有缓存顺序 独立进程 A、B，串行", order, "逆序协程与五线程",
          2 + 3 * len(order), "份文稿各三轮", flush=True)


def main(option: str) -> None:
    if not __debug__:
        raise RuntimeError("不能关闭私有缓存验收断言")
    logging.getLogger("docrestore").setLevel(logging.ERROR)
    with pytest.MonkeyPatch.context() as patch:
        install_canvas_stubs(patch)
        install_transport(patch)
        if option in ("A", "B"):
            print(json.dumps(asyncio.run(sample(option))))
            return
        budget = {"normal": 12, "extended": 64}[option]
        asyncio.run(fixed())
        generated(budget)
        ordering()


if __name__ == "__main__":
    main(sys.argv[1])
