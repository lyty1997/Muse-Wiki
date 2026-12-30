# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""按合成来源和允许的操作预标预期，不从流水线执行结果推断是否应当发送。"""

from __future__ import annotations

import json
from collections import Counter
from hashlib import sha256
from pathlib import Path
from typing import Literal

from docrestore.llm.circuit_breaker import CircuitBreakerConfig, get_breaker
from docrestore.pipeline.config import PIIConfig
from tests.pipeline.resume_cases import (
    ADDED, CLUE, FINAL_CLUE, FIRST, SECOND, ResumeCase,
)

Seed = Literal["none", "split", "whole", "added"]
Action = Literal["run", "remove", "invalidate", "replace", "interrupt", "outage"]

# 单页来源的实际对外页名。拼接预期使用预标段界，不调用生产切段、键或重组函数。
_HEADER = "<!-- page: page-000001.img -->\n"
_INVALID = b"{"
_FALLBACK = "pii_reply_redaction_fallback"
_INCOMPLETE = "pii_entity_check_incomplete"


class Document:
    """两段私有文稿。第二段及已存整篇是对照，首段可以缺失、损坏或被替换。"""

    def __init__(self, case: ResumeCase, seed: Seed) -> None:
        self.case = case
        self.seed = seed
        self.source = case.source
        split = self.source.index(f"## {SECOND}")
        self.first = _HEADER + self.source[:split]
        tail = self.source[split:]
        self.second = (FIRST + "\n" if case.overlap else "") + tail
        self.second_reply = self.second
        if seed in ("split", "added"):
            self.second_reply += "\n\n" + (CLUE if seed == "split" else ADDED)
        # 精确回显剥离重叠行。合成的改写回复按其实际返回的内容参与拼接。
        combined = tail if seed in ("none", "whole") else self.second_reply
        self.whole = self.first + combined
        self.slot: str | None = None
        self.final: str | None = None
        self.path: Path | None = None
        self.receipts: list[str] = []

    def _check_files(self) -> None:
        expected = [("seg", self.second_reply)]
        if self.slot is not None:
            expected.append(("seg", self.slot))
        if self.final is not None:
            expected.append(("final", self.final))
        rows = []
        for key, payload in self.case.entries().items():
            assert key.stat().st_mode & 0o077 == 0
            kind = key.name.split("_", 1)[0]
            text = "" if payload == _INVALID else json.loads(payload)["markdown"]
            rows.append((kind, text))
        assert Counter(rows) == Counter(expected)

    def _observe(
        self, requests: list[tuple[str, str]], body: str, codes: set[str],
        warning: str = "",
    ) -> None:
        case = self.case
        assert [(c.stage, c.body) for c in case.calls] == requests
        for call in case.calls:
            assert call.endpoint == f"https://{case.label}.invalid/v1"
            assert call.model == "openai/stub"
            assert call.body in call.messages
            assert call.prediction == (call.body if case.prediction else None)
        assert codes == ({warning} if warning else set())
        delivered = (case.out / "document.md").read_text("utf-8")
        if warning == _INCOMPLETE:
            notice, separator, delivered = delivered.partition("\n\n")
            assert separator
            assert notice
        assert delivered == body + "\n"
        self._check_files()
        # 同一文稿在独立进程和并发中的完整消息、输出与缓存字节应相同。
        receipt = (
            [(c.stage, c.endpoint, c.fields, c.prediction) for c in case.calls],
            delivered, sorted(codes),
            sorted((p.name, sha256(raw).hexdigest())
                   for p, raw in case.entries().items()),
        )
        self.receipts.append(sha256(json.dumps(receipt).encode()).hexdigest())

    async def warm(self, *, missing: bool = False, interrupted: bool = False) -> None:
        case = self.case
        case.seed_context = self.seed
        case.fail_first, case.fail_final = missing, interrupted
        # 此处独立控制每次传输失败。端点熔断窗口由专门的集成测试验证。
        await get_breaker("openai/stub", case.endpoint, config=CircuitBreakerConfig(
            min_failures=32,
        ))
        expected = [
            ("first", self.first), ("second", self.second), ("final", self.whole),
        ]
        draft = self.whole
        if not interrupted:
            if self.seed in ("whole", "split"):
                draft += "\n\n" + (CLUE if self.seed == "whole" else FINAL_CLUE)
            self.final = draft
        if case.repeated:
            expected.append(("retry", draft))
        if not missing:
            self.slot = self.first
        codes = await case.run(protected=())
        self._observe(expected, draft.removeprefix(_HEADER), codes)
        if self.slot:
            self.path = case.first_path()
        case.fail_first, case.fail_final = False, False
        case.seed_context, case.recognize = "none", True

    def _change(self, action: Action) -> None:
        if action in ("remove", "interrupt") and self.slot is not None:
            assert self.path is not None
            self.path.unlink()
            self.slot = None
        if action == "invalidate":
            assert self.path is not None
            self.path.write_bytes(_INVALID)
            self.slot = ""
        if action == "replace":
            assert self.path is not None
            payload = json.loads(self.path.read_bytes())
            self.slot = self.first + CLUE
            payload["markdown"] = self.slot
            self.path.write_text(json.dumps(payload), encoding="utf-8")

    def _known(self) -> tuple[str, ...]:
        """仅按合成轨迹预标的识别时点判断，缺失的旧回复无法提供新证据。"""
        if self.seed == "split" and self.final is not None:
            return FIRST, SECOND
        if (
            self.seed in ("split", "added")
            or self.seed == "whole" and self.final is not None and CLUE in self.final
            or self.slot == self.first + CLUE
        ):
            return (FIRST,)
        return ()

    def _normal_requests(self) -> list[tuple[str, str]]:
        requests = []
        if not self.slot:
            requests.append(("first", self.first))
            if not self.case.fail_first:
                self.slot = self.first
        if self.final is None:
            requests.append(("final", self.whole))
            self.final = self.whole
        if self.case.repeated:
            requests.append(("retry", self.whole))
        return requests

    async def step(self, action: Action) -> None:
        self._change(action)
        before = self.case.entries()
        known = self._known()
        self.case.outage = action == "outage"
        self.case.fail_first = action == "interrupt"
        requests: list[tuple[str, str]] = []
        names: tuple[str, ...] = ()
        warning = ""
        body = self.source
        if known and self.case.outage:
            warning = _INCOMPLETE
        elif known:
            names = known
            warning = _FALLBACK
            # 无重叠的两段都合格时，只有进入整篇才能识别第一处。此时回退
            # 到已核准的段拼接，保留其中不敏感的说明，仍须剔除整篇新增线索。
            if (self.seed == "split" and not self.case.overlap
                    and self.slot == self.first):
                body += "\n\n" + CLUE
            for name in names:
                body = body.replace(name, PIIConfig().person_name_placeholder)
        else:
            requests = self._normal_requests()

        codes = await self.case.run(protected=names)
        self._observe(requests, body, codes, warning)
        if warning:
            assert self.case.entries() == before
        elif self.slot:
            self.path = self.case.first_path()
