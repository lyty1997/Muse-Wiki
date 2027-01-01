# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""合成来源、可控识别时点和发送边界。每项观察都由本次任务独立持有。"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from unittest.mock import AsyncMock, MagicMock

import pytest

from docrestore.llm.base import BaseLLMRefiner
from docrestore.llm.circuit_breaker import reset_all_breakers
from docrestore.llm.egress_gate import current_egress_policy
from docrestore.models import LayoutRegion
from docrestore.output.doc_meta_sidecar import load_doc_meta
from docrestore.output.layout_sidecar import load_doc_layout
from docrestore.pipeline.config import (
    LLMConfig, OCRConfig, PIIConfig, PipelineConfig, PowerPointRestoreConfig,
)
from docrestore.pipeline.pipeline import Pipeline
from docrestore.privacy import document, guard
from docrestore.privacy.ner import EntityOccurrence, NERUnavailableError
from tests.pipeline.test_pii_early_window import _make_page

FIRST = "Mindy Grale"
SECOND = "Rowan Black"
CLUE = "joined the meeting"
FINAL_CLUE = "welcomed the visitors"
LAST = "Last section"
ENTITY = "&#64;"
ADDED = "Sonia Ferris"
_ACTIVE: ContextVar[ResumeCase] = ContextVar("synthetic_document")
_REVIEWER = "Nina Parks"
_APPROVAL = " reviewed the draft."
Fields = tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Request:
    """在传输替身记录真实去向参数和两种载荷，不读取凭据。"""

    stage: str
    endpoint: str
    model: str
    fields: Fields
    body: str
    prediction: str | None
    protected_document: bool

    @property
    def messages(self) -> str:
        return "\n".join(text for _, text in self.fields)


@dataclass
class ResumeCase:
    """同一来源重复运行，预热、故障和识别能力单独控制。"""

    root: Path
    overlap: int
    repeated: bool
    prediction: bool = True
    label: str = "sample"
    recognize: bool = False
    seed_context: Literal["split", "whole", "recovered", "added", "none"] = "split"
    fail_first: bool = False
    fail_second: bool = False
    fail_final: bool = False
    final: bool = True
    third: bool = False
    outage: bool = False
    rewrite_first: bool = False
    calls: list[Request] = field(default_factory=list)
    expected: list[Fields] = field(default_factory=list)

    @property
    def endpoint(self) -> str:
        return f"https://{self.label}.invalid/v1"

    @property
    def out(self) -> Path:
        return self.root / "out"

    @property
    def source(self) -> str:
        lines = "\n".join(f"line {i} discussion about home." for i in range(46))
        notes = "Notes about the new public documents and their processing."
        tail = "\n\n## Repeat\n\nX1\n\n## Repeat\n\nX2." if self.repeated else ""
        if self.third:
            padding = "\n".join(f"note {i} discussion about gear." for i in range(46))
            tail += f"\n\n{padding}\n\n## {LAST}\n\n| 项 |\n|---|\n| /a+b{ENTITY}a.b |"
        return f"{lines}\n\n{FIRST}\n\n## {SECOND}\n\n{notes} {self.label}{tail}"

    def entries(self) -> dict[Path, bytes]:
        folder = self.out / ".llm_cache_private_v2"
        return {file: file.read_bytes() for file in folder.rglob("*.json")}

    def first_path(self) -> Path:
        # 由输入中首段独有的首行确定真实落盘项，不复用待测的键计算。
        marker = self.source.splitlines()[0].encode()
        path, = [
            file for file, data in self.entries().items()
            if file.name.startswith("seg_") and marker in data
        ]
        return path

    def detect(self, text: str) -> tuple[list[str], list[str]]:
        return [text[m.start:m.end] for m in self.detect_occurrences(text)], []

    def detect_occurrences(self, text: str) -> tuple[EntityOccurrence, ...]:
        # 动态提示独有的已知项，独立于文稿的识别时机和故障。另一处同形技术名不遮盖。
        reviewer = text.find(_REVIEWER + _APPROVAL)
        if reviewer >= 0:
            end = reviewer + len(_REVIEWER)
            return (EntityOccurrence(reviewer, end, "person_name"),)
        if not self.recognize or not any(c in text for c in (CLUE, FINAL_CLUE, ADDED)):
            return ()
        if self.outage:
            raise NERUnavailableError("synthetic")
        if ADDED in text:
            return tuple(
                EntityOccurrence(text.index(n), text.index(n) + len(n), "person_name")
                for n in (FIRST, ADDED) if n in text
            )
        name = SECOND if FINAL_CLUE in text else FIRST
        start = text.find(name)
        if start < 0:
            return ()
        return (EntityOccurrence(start, start + len(name), "person_name"),)

    async def run(self, *, protected: tuple[str, ...]) -> set[str]:
        """经真实 process_many、磁盘和请求构造，分别核对各处预标保护。"""
        self.calls.clear()
        self.expected.clear()
        llm = LLMConfig(
            provider="cloud", model="openai/stub", api_key="fixture",
            api_base=self.endpoint, enable_refine=True, enable_final_refine=self.final,
            enable_prediction=self.prediction, enable_cache=True,
            enable_gap_fill=False, segment_overlap_lines=self.overlap,
        )
        pipe = Pipeline(PipelineConfig(
            llm=llm, ocr=OCRConfig(enable_content_crop=False),
        ))
        page = _make_page(self.out, "page", self.source)
        page.layout_regions = [
            LayoutRegion((0, 0, 200, 20), "text", FIRST),
            LayoutRegion((0, 30, 200, 60), "text", SECOND),
        ]
        engine = MagicMock()
        engine.ocr = AsyncMock(return_value=page)
        pipe.set_ocr_engine(engine)
        pii = PIIConfig(enable=True, redact_person_name=True, redact_org_name=False)
        token = _ACTIVE.set(self)
        try:
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(pipe, "_scan_task_images", AsyncMock(
                    return_value=[page.image_path],
                ))
                result = await pipe.process_many(
                    self.root, self.out, llm=llm, pii=pii,
                    ppt=PowerPointRestoreConfig(enable=False, rectify=False),
                )
        finally:
            _ACTIVE.reset(token)

        # 断言在传输替身之外执行，精修失败回退不能吞掉测试中的异常。
        for call, fields in zip(self.calls, self.expected, strict=True):
            assert call.fields == fields
            assert call.endpoint == self.endpoint
            assert call.model == llm.model
            assert call.protected_document
            assert call.body
            assert call.prediction == (call.body if self.prediction else None)
            for name in protected:
                assert name not in call.messages
                assert name not in (call.prediction or "")
        meta, layout = load_doc_meta(self.out), load_doc_layout(self.out)
        assert meta is not None
        assert layout is not None
        expected = [
            pii.person_name_placeholder if name in protected else name
            for name in (FIRST, SECOND)
        ]
        assert [block.text for block in layout.pages[0].blocks] == expected
        for body in (result.markdown, result.output_path.read_text("utf-8")):
            assert self.label in body
            assert all(name not in body for name in protected)
            assert all(value in body for value in expected)
            assert body.count(pii.person_name_placeholder) >= expected.count(
                pii.person_name_placeholder,
            )
        codes = {w.code for w in result.warnings}
        assert codes == {w.code for w in meta.warnings}
        return codes


async def _send(
    *, messages: list[dict[str, str]], model: str, base_url: str = "",
    prediction: dict[str, str] | None = None, **_: object,
) -> SimpleNamespace:
    case = _ACTIVE.get()
    user = messages[-1]["content"]
    if "segment=" in user:
        stage = {"1": "first", "2": "second", "3": "third"}.get(
            user.partition("segment=")[2].partition("/")[0], "unknown",
        )
        kind = "正文"
    else:
        stage = "retry" if "这是重试调用" in user else "final"
        kind = "文档"
    body = user.partition(f"---{kind}开始---\n")[2].partition(f"\n---{kind}结束---")[0]
    # 只保留传输发生时的事实，不能事后读取仍会改变的任务策略。
    policy = current_egress_policy()
    case.calls.append(Request(
        stage, base_url, model, tuple((m["role"], m["content"]) for m in messages),
        body, prediction["content"] if prediction is not None else None,
        policy is not None and policy.document_mode is True
        and policy.pii_enabled is True and policy.guard is not None
        and not policy.block_cloud,
    ))
    if (stage == "first" and case.fail_first or stage == "second" and case.fail_second
            or stage == "final" and case.fail_final):
        raise RuntimeError("synthetic interrupt")
    if stage == "third":
        body = body.replace(ENTITY, "@")
    elif case.seed_context == "added" and stage == "second":
        body += "\n\n" + ADDED
    elif case.seed_context == "recovered" and stage == "second":
        body += "\n\n" + FINAL_CLUE
    elif case.seed_context == "whole" and stage == "final":
        body += "\n\n" + CLUE
    elif case.seed_context == "split":
        if stage == "first" and case.rewrite_first:
            body += "\n\nSupplementary context"
        elif stage in {"second", "final"}:
            body += "\n\n" + (CLUE if stage == "second" else FINAL_CLUE)
    return SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content=body), finish_reason="stop",
    )])


def install_transport(patch: pytest.MonkeyPatch) -> None:
    """只装一次替身，检测结果和请求队列随调用上下文隔离。"""
    # 替换 acompletion 本身就会导入客户端，须先阻止其初始化时联网取价。
    patch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    reset_all_breakers()
    patch.setattr(guard, "get_detector", lambda _: _ACTIVE.get())
    patch.setattr(document, "get_detector", lambda _: _ACTIVE.get())
    from tests.support.llm_slot import bind_slot

    bind_slot(patch)
    patch.setattr("litellm.acompletion", _send)
    build = BaseLLMRefiner._build_kwargs

    def with_prompt(
        refiner: BaseLLMRefiner, messages: list[dict[str, str]], *,
        prediction_content: str | None = None,
    ) -> dict[str, object]:
        case = _ACTIVE.get()
        # 发往闸口前冻结模板与实际正文。正文及预测另由预标分段核对。
        original = tuple((m["role"], m["content"]) for m in messages)
        context = f" {_REVIEWER} protocol for {case.label}."
        prompt = _REVIEWER + _APPROVAL + context
        marked = PIIConfig().person_name_placeholder + _APPROVAL + context
        roles = ("system", "user")
        case.expected.append(tuple((role, marked) for role in roles) + original)
        probes = [{"role": role, "content": prompt} for role in roles]
        return build(refiner, probes + messages, prediction_content=prediction_content)

    patch.setattr(BaseLLMRefiner, "_build_kwargs", with_prompt)


async def crossed_failures(root: Path, *, missing: bool, third: bool) -> int:
    """两轮不同阶段中断后，从真实回退拼接找回上一轮的整篇证据。"""
    case = ResumeCase(
        root, 0, False, seed_context="whole", fail_first=missing,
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
    reruns = 3
    for _ in range(reruns):
        codes = await case.run(protected=(FIRST, SECOND))
        assert "pii_reply_redaction_fallback" in codes
        assert not case.calls
        assert case.entries() == old
    return 2 + reruns
