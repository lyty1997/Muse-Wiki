# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""已授权需求、一次观测、代次和执行参数必须同时成立，候选才有资格比较。"""

from __future__ import annotations

import time
from dataclasses import replace
from unittest.mock import Mock

import pytest

from docrestore.ocr import gpu_detect
from docrestore.ocr.gpu_detect import GPUInfo
from docrestore.ocr.hardware_profile import apply_ocr_acceleration_profile
from docrestore.pipeline.config import LLMConfig, OCRConfig, PIIConfig
from docrestore.pipeline.resources import (
    LANGUAGE,
    Binding,
    Card,
    Owner,
    Peak,
    Plan,
    Request,
    Settings,
    Snapshot,
    Stage,
    Step,
    Verdict,
    assess,
    demand,
    options,
    snapshot,
    visible,
)
from docrestore.pipeline.scheduler import PipelineScheduler

_BUS = "00000000:01:00.0"
_SECOND = "00000000:02:00.0"
_GPU = Settings("weights1", "runtime1", "fp16", (0,), 4, 2, 8192, 18)
_CPU = Settings("weights1", "runtime2", "fp16", (), 8, 1, 8192, 0)


def _hardware(free: int | None = 8200) -> Snapshot:
    return Snapshot(1, 100, 12, 8192, (
        Card(0, _BUS, 12282, free, margin_mib=512, foreign=False),
        Card(1, _SECOND, 12282, 8200, margin_mib=512, foreign=False),
    ), (1, 0))


def _step(
    stage: Stage = Stage.LAYOUT, settings: Settings = _GPU, *,
    vram: int = 3200, owner: Owner = Owner.PROCESS, window: int = 1,
) -> Step:
    gpu = settings.devices
    proof = Binding(
        settings, owner, 7, 1, gpu, (0,) if gpu else (),
        ((_BUS,) if gpu == (0,) else (_SECOND,)) if gpu else (),
        executor=2 if stage in LANGUAGE else 1,
    )
    pixels = 12_000_000 if stage in (Stage.LAYOUT, Stage.PRIMARY) else 0
    return Step(
        Request(1, stage, settings, owner, True, 7, pixels=pixels), proof,
        Peak(2048, 2400 if gpu else 0, 500 if gpu else 0,
             vram if gpu else 0, window, settings, pixels=pixels),
    )


def _status(h: Snapshot, *steps: Step) -> str:
    plan = Plan("fixed", (steps,))
    return assess(h, plan, now_ns=104, max_age_ns=5).reason


def test_definitive_cache_missing_gap_and_local_detection() -> None:
    model = LLMConfig(model="test", llama_swap=True, enable_refine=False)
    plain = demand("photo", model, PIIConfig())
    assert not plain.needs_llm
    assert plain.required == {
        Stage.PREPARE, Stage.LAYOUT, Stage.GUARD, Stage.PRIMARY, Stage.AUDIT,
    }
    pii = PIIConfig(enable=True)
    assert demand("code", model, pii).required == {Stage.ENTITY, Stage.PRIMARY}
    pii.ner_backend = "none"
    assert demand("pdf", model, pii).required == {Stage.PRIMARY}
    model.enable_refine = True
    mixed = demand("photo", model, pii)
    assert mixed.needs_llm
    assert mixed.conditional == {Stage.GAP, Stage.FINAL, Stage.REOCR}
    assert demand("ppt", model, pii).required == {Stage.PRIMARY, Stage.REFINE}
    assert Stage.REOCR in demand("photo", model, pii, gaps=True).required
    assert Stage.GAP not in demand("photo", model, pii, gaps=False).conditional
    assert Stage.GAP not in demand(
        "photo", model, pii, gaps=True, supports_reocr=False,
    ).required
    warm = demand("photo", model, pii, verified=frozenset(Stage))
    assert warm.required == {Stage.PREPARE, Stage.AUDIT}
    assert not warm.needs_llm
    assert warm.reused.issuperset(LANGUAGE)


@pytest.mark.parametrize(("free", "profile", "fit"), [
    (1848, "gpu_low", "peak_exceeds_headroom"),
    (7999, "gpu_low", "peak_exceeds_headroom"),
    (8000, "gpu_balanced", "verified"),
    (11850, "gpu_balanced", "verified"),
    (None, "gpu_balanced", "memory_unknown"),
])
def test_recommendation_is_not_live_admission(
    free: int | None, profile: str, fit: str,
) -> None:
    # 既有推荐在缺空闲量时使用总量，不能把推荐当成当前可以启动的依据。
    card = GPUInfo(index="0", name="synthetic", memory_total_mb=12282,
                   memory_free_mb=free)
    config, _ = apply_ocr_acceleration_profile(OCRConfig(), gpus=[card])
    assert config.resolved_ocr_acceleration_profile == profile
    requested = _step(Stage.PRIMARY, vram=7488)
    assert _status(_hardware(free), requested) == fit
    assert requested.request.target is _GPU


@pytest.mark.parametrize(("free", "reason"), [
    (4095, "memory_low"), (4096, "verified"),
    (4097, "verified"), (None, "memory_unknown"),
])
def test_layout_floor_plus_live_commitments(free: int | None, reason: str) -> None:
    h = _hardware(free)
    assert _status(h, _step()) == reason
    assert _status(h, _step(settings=_CPU)) == "verified"
    if reason == "verified":
        assert _status(h, _step(vram=3999)) == "peak_exceeds_headroom"
        pressure = replace(h, cards=(replace(h.cards[0], promised_mib=500),))
        assert _status(pressure, _step()) == "peak_exceeds_headroom"
        assert _status(_hardware(2000), _step()) == "memory_low"


def test_mapping_reorder_missing_slot_and_invisible_device() -> None:
    assert visible(None, [1, 0]) == (0, 1)
    assert visible("", [1]) == ()
    assert visible("1,0", [0, 1]) == (1, 0)
    for bad in ("0,0", "GPU-x", "2,1", "01", "0,-1,1"):
        assert visible(bad, [0, 1]) is None
    step = _step()
    assert step.binding
    mask = replace(step.binding, mask=(1, 0))
    h = _hardware()
    assert _status(h, replace(step, binding=mask)) == "mapping_changed"
    valid = replace(step, binding=replace(mask, logical=(1,)))
    assert _status(h, valid) == "verified"
    assert _status(replace(h, allowed=()), step) == "mapping_changed"
    swapped = replace(h, cards=(replace(h.cards[0], pci=_SECOND),))
    assert _status(swapped, step) == "physical_changed"
    assert _status(replace(h, cards=()), step) == "gpu_missing"
    assert _status(replace(h, cards=(), allowed=()), _step(settings=_CPU)) == "verified"


def test_status_does_not_expand_authority_or_reuse_stale_readbacks() -> None:
    step = _step(Stage.REFINE, owner=Owner.UNIT)
    assert step.binding
    h = _hardware()
    assert _status(h, replace(step, binding=None)) == "missing_binding"
    denied = replace(step.request, authorized=False)
    assert _status(h, replace(step, request=denied)) == "not_authorized"
    assert _status(h, replace(step, peak=None)) == "peak_unknown"
    for attr in (
        replace(_GPU, slots=1), replace(_GPU, devices=(1,)), replace(_GPU, threads=2),
        replace(_GPU, runtime="v2"), replace(_GPU, offload=0),
        replace(_GPU, context=4096), replace(_GPU, precision="int8"),
    ):
        altered = replace(step, binding=replace(step.binding, actual=attr))
        assert _status(h, altered) == "settings_changed"
    old = replace(step, binding=replace(step.binding, generation=6))
    assert _status(h, old) == "generation_changed"
    assert _status(replace(h, epoch=2), step) == "generation_changed"
    assert _status(replace(h, measured_ns=97), step) == "stale_snapshot"
    assert _status(replace(h, measured_ns=105), step) == "stale_snapshot"
    busy = replace(step, request=replace(step.request, concurrent=3))
    assert _status(h, busy) == "slots_exceeded"
    foreign = replace(step.binding, owner=Owner.EXTERNAL)
    assert _status(h, replace(step, binding=foreign)) == "owner_changed"
    remote = _step(Stage.REFINE, _CPU, owner=Owner.REMOTE)
    assert remote.binding
    assert _status(h, remote) == "sharing_unknown"
    proof = replace(remote.binding, independent=True)
    assert _status(h, replace(remote, binding=proof)) == "verified"


def test_coexistence_needs_same_window_and_independent_peaks() -> None:
    h = _hardware()
    layout = _step()
    language = _step(Stage.REFINE)
    assert _status(h, layout, language) == "verified"
    assert _status(h, layout, _step(Stage.REFINE, window=2)) == "unproven_overlap"
    assert _status(_hardware(6000), layout, language) == "peak_exceeds_headroom"
    split = _step(Stage.REFINE, replace(_GPU, devices=(1,)), window=2)
    assert _status(_hardware(6000), layout, split) == "verified"
    for foreign, reason in ((True, "foreign_holder"), (None, "ownership_unknown")):
        pressure = replace(h, cards=(replace(h.cards[0], foreign=foreign),))
        assert _status(pressure, layout) == reason
    assert _status(replace(h, cores=7), layout, language) == "cpu_busy"
    assert _status(replace(h, ram_mib=4000), layout, language) == "ram_low"
    assert _status(replace(h, ram_mib=None), layout) == "host_unknown"


def test_only_distinct_executed_plans_can_enter_ranking() -> None:
    step = _step()
    plan = Plan("fixed", ((step,),))
    same = replace(plan, name="also-fixed")
    page = replace(plan, name="page", batch=1)
    bad = Plan("invalid", ((replace(step, peak=None),),))
    h = _hardware()
    result = options(h, [plan, same, page, bad], required=(step.request,),
                     now_ns=100, max_age_ns=2)
    assert result.usable == (plan, page)
    assert result.aliases == (("also-fixed", "fixed"),)
    assert [r.verdict for r in result.excluded] == [Verdict.UNKNOWN]
    assert PipelineScheduler.feasible(
        replace(h, measured_ns=time.monotonic_ns()), [plan],
        required=(step.request,), max_age_ns=10**9,
    ).usable == (plan,)


def test_actual_inventory_separates_physical_slot_from_public_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = Mock(returncode=0, stdout=f"0, demo, 12282, 8000, 8.9, {_BUS}\n")
    monkeypatch.setattr(gpu_detect, "shutil", Mock(which=Mock(return_value="smi")))
    monkeypatch.setattr(gpu_detect, "subprocess", Mock(run=Mock(return_value=proc)))
    cards = gpu_detect._probe_nvidia_smi()
    assert cards
    assert _BUS not in cards[0].model_dump_json()
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")
    live = snapshot(4, margin_mib=512, inventory=cards)
    assert live.cards[0].pci == _BUS
    assert live.allowed == (0,)
    assert live.cards[0].foreign is None
    assert live.cards[0].available == 7488


def test_overlapping_callers_share_actual_slots_and_one_generation() -> None:
    h = _hardware()
    first = _step(Stage.REFINE, owner=Owner.UNIT)
    second = replace(first, request=replace(first.request, task=2, concurrent=2))
    assert _status(h, first, second) == "slots_exceeded"
    assert first.binding
    old = replace(
        first, request=replace(first.request, task=2, generation=6),
        binding=replace(first.binding, generation=6),
    )
    assert _status(h, first, old) == "generation_changed"


def test_physical_mapping_rejects_host_mask_enlargement() -> None:
    step = _step()
    assert step.binding
    proof = replace(step.binding, mask=(0, 1))
    h = replace(_hardware(), allowed=(0,))
    assert _status(h, replace(step, binding=proof)) == "mapping_changed"


def test_mismatched_or_absent_peak_evidence() -> None:
    step = _step()
    assert step.peak
    before = replace(step.peak, binding=replace(_GPU, slots=4))
    assert _status(_hardware(), replace(step, peak=before)) == "peak_unknown"
    assert _status(_hardware(), replace(
        step, peak=Peak(1024, 0, 0, 0, 1, _GPU, pixels=12_000_000),
    )) == "invalid_peak"


def test_pinned_lost_device_and_temporary_pressure() -> None:
    step = _step()
    assert step.binding
    pinned = replace(step, request=replace(step.request, pinned=True))
    assert _status(_hardware(4095), pinned) == "memory_low"
    assert _status(_hardware(None), pinned) == "memory_unknown"
    assert _status(replace(_hardware(), cards=()), pinned) == "gpu_missing"
    assert _status(replace(_hardware(), allowed=None), pinned) == "mapping_unknown"
    assert _status(_hardware(), replace(
        step, binding=replace(step.binding, locations=None),
    )) == "physical_unknown"


def test_larger_workload_cannot_borrow_another_batch_peak() -> None:
    step = _step()
    assert step.peak
    bigger = replace(step.request, pixels=48_000_000)
    assert _status(_hardware(), replace(step, request=bigger)) == "peak_unknown"
    wider = replace(step.request, concurrent=2)
    assert _status(_hardware(), replace(step, request=wider)) == "peak_unknown"
    assert _status(_hardware(), replace(
        step, request=wider, peak=replace(step.peak, concurrent=2),
    )) == "verified"


def test_filter_keeps_fixed_owner_and_does_not_drop_a_stage() -> None:
    fixed = _step()
    second = _step(Stage.REFINE)
    plan = Plan("fixed", ((fixed, second),))
    swapped = Plan("reordered", ((second, fixed),))
    omitted = Plan("skip", ((fixed,),))
    changed = Plan("cpu", ((_step(settings=_CPU), second),))
    required = (replace(fixed.request, pinned=True), second.request)
    result = options(_hardware(), [plan, swapped, omitted, changed],
                     required=required, now_ns=100, max_age_ns=10)
    assert result.usable == (plan,)
    assert result.aliases == (("reordered", "fixed"),)
    assert [r.reason for r in result.excluded] == ["workload_changed", "pinned"]
    unauthorized = (replace(fixed.request, authorized=False), second.request)
    assert not options(_hardware(), [plan], required=unauthorized,
                       now_ns=100, max_age_ns=10).usable


def test_missing_generation_or_same_physical_card_twice() -> None:
    step = _step()
    assert step.binding
    bad = replace(step, request=replace(step.request, generation=0),
                  binding=replace(step.binding, generation=0))
    assert _status(_hardware(), bad) == "generation_unknown"
    h = _hardware()
    h = replace(h, cards=(h.cards[0], replace(h.cards[1], pci=_BUS)))
    assert _status(h, step) == "physical_unknown"
