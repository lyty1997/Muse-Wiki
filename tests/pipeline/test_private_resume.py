# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: Apache-2.0

"""部分命中要先收集证据，再检查实际发送。正常中断后应能单独补段。"""

import json
from pathlib import Path

import pytest

from docrestore.llm.circuit_breaker import reset_all_breakers
from tests.pipeline.resume_cases import (
    ADDED, CLUE, ENTITY, FINAL_CLUE, FIRST, LAST, SECOND, ResumeCase, install_transport,
)

pytestmark = pytest.mark.usefixtures("stub_canvas_stages")


@pytest.mark.parametrize("initial", ["hit", "removed", "failed"])
@pytest.mark.parametrize("overlap", [0, 1])
@pytest.mark.parametrize("repeated", [False, True])
async def test_partial_cache_precedes_first_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    initial: str, overlap: int, *, repeated: bool,
) -> None:
    install_transport(monkeypatch)
    case = ResumeCase(tmp_path, overlap, repeated, fail_first=initial == "failed")
    await case.run(protected=())
    stages = ["first", "second", "final"] + (["retry"] if repeated else [])
    assert [call.stage for call in case.calls] == stages
    assert (FIRST in case.calls[1].body) is bool(overlap)
    assert CLUE in case.calls[2].body
    if initial == "removed":
        case.first_path().unlink()
    old = case.entries()
    assert len(old) == (3 if initial == "hit" else 2)
    assert sum(FINAL_CLUE.encode() in raw for raw in old.values()) == 1
    # 次段或原文回退拼接可以识别第一处。仅整篇旧回复能识别第二处。
    case.recognize = True
    case.seed_context = "none"
    for _ in range(3):
        codes = await case.run(protected=(FIRST, SECOND))
        assert "pii_reply_redaction_fallback" in codes
        assert not case.calls
        assert case.entries() == old


@pytest.mark.parametrize("prediction", [False, True])
async def test_retry_without_new_protection_can_recover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, prediction: bool,
) -> None:
    """无已知保护的同形词不能导致封锁或额外调用。"""
    install_transport(monkeypatch)
    case = ResumeCase(
        tmp_path, 1, False, prediction=prediction, seed_context="none",
        recognize=True, fail_first=True,
    )
    for fail, expected in (
        (True, ["first", "second", "final"]), (True, ["first"]),
        (False, ["first"]), (False, []),
    ):
        case.fail_first = fail
        codes = await case.run(protected=())
        assert [call.stage for call in case.calls] == expected
        assert "pii_reply_redaction_fallback" not in codes
        assert len(case.entries()) == (2 if fail else 3)


async def test_missing_history_does_not_authorize_guessing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_transport(monkeypatch)
    case = ResumeCase(tmp_path, 1, False, rewrite_first=True)
    await case.run(protected=())
    assert "Supplementary context" in case.calls[2].body
    case.first_path().unlink()
    # 在本轮第一次识别前已缺失不可还原的改写，第二个姓名没有可关联的识别证据。
    old = case.entries()
    case.recognize = True
    case.seed_context = "none"
    for _ in range(2):
        codes = await case.run(protected=(FIRST,))
        assert "pii_reply_redaction_fallback" in codes
        assert not case.calls
        assert case.entries() == old


@pytest.mark.parametrize("final", ["failed", "hit", "disabled"])
async def test_merged_input_evidence_is_independent_of_final_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, final: str,
) -> None:
    """段回复只识别出模型新增姓名，旧拼接稿能同时识别另一段的来源姓名。"""
    install_transport(monkeypatch)
    case = ResumeCase(
        tmp_path, 0, False, seed_context="added",
        final=final != "disabled", fail_final=final == "failed",
    )
    await case.run(protected=())
    assert [call.stage for call in case.calls] == (
        ["first", "second"] + (["final"] if case.final else [])
    )
    assert FIRST in case.calls[0].body
    assert FIRST not in case.calls[1].body
    old = case.entries()
    assert len(old) == 2 + int(final == "hit")
    assert any(ADDED.encode() in raw for raw in old.values())
    if case.final:
        assert FIRST in case.calls[-1].body
        assert ADDED in case.calls[-1].body
    case.seed_context, case.fail_final, case.recognize = "none", False, True
    for _ in range(3):
        codes = await case.run(protected=(FIRST, ADDED))
        assert "pii_reply_redaction_fallback" in codes
        assert not case.calls
        assert case.entries() == old


@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize("third", [False, True])
async def test_successive_interruptions_keep_fallback_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, missing: bool, third: bool,
) -> None:
    """先断次段，后断整篇。仅中间那一段回退时仍须查到首轮整稿。"""
    install_transport(monkeypatch)
    case = ResumeCase(
        tmp_path, 0, False, seed_context="whole", fail_first=missing,
        fail_second=True, third=third,
    )
    await case.run(protected=())
    assert [call.stage for call in case.calls] == (
        ["first", "second"] + (["third"] if third else []) + ["final"]
    )
    first_input = case.calls[-1].body
    if third:
        assert ENTITY in case.calls[-2].body
        assert LAST in first_input
        assert ENTITY not in first_input
    assert SECOND in first_input
    assert FINAL_CLUE not in first_input
    assert any(CLUE.encode() in raw for raw in case.entries().values())

    # 模拟重启后的第二次预热。磁盘记录保留，上次进程的端点故障窗口已结束。
    reset_all_breakers()
    case.seed_context = "recovered"
    case.fail_second, case.fail_final = False, True
    await case.run(protected=())
    assert [call.stage for call in case.calls] == (
        (["first"] if missing else []) + ["second", "final"]
    )
    assert FINAL_CLUE in case.calls[-1].body
    old = case.entries()
    assert len(old) == 3 + int(third) - int(missing)
    assert any(FINAL_CLUE.encode() in raw for raw in old.values())

    case.recognize = True
    case.seed_context, case.fail_final, case.fail_first = "none", False, False
    for _ in range(3):
        codes = await case.run(protected=(FIRST, SECOND))
        assert "pii_reply_redaction_fallback" in codes
        assert not case.calls
        assert case.entries() == old


async def test_rejected_neighbor_preserves_actual_fallback_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """另一段的旧回复不保真，实际回退拼接仍能命中含首段证据的整稿。"""
    install_transport(monkeypatch)
    case = ResumeCase(tmp_path, 0, False, seed_context="whole")
    await case.run(protected=())
    case.first_path().unlink()
    second, = (p for p in case.entries() if p.name.startswith("seg_"))
    entry = json.loads(second.read_bytes())
    entry["markdown"] = entry["markdown"].replace(f"## {SECOND}", "## Revised")
    second.write_text(json.dumps(entry), "utf-8")
    old = case.entries()
    case.recognize = True
    case.seed_context = "none"
    for _ in range(2):
        codes = await case.run(protected=(FIRST,))
        assert "pii_record_preservation_fallback" in codes
        assert "pii_reply_redaction_fallback" in codes
        assert not case.calls
        assert case.entries() == old
