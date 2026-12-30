# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""合成样本的原文、独立树、精修和 C1 对照。固定输入和生成输入共用断言。"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from docrestore.library.chunk_input import Document
from docrestore.library.chunks import _Builder
from docrestore.output.markdown_refs import ReadingDocument
from docrestore.pipeline.pipeline import _preserves_document
from tests.library.test_reading import parse

from .oracle import Expected, Oracle


def chunks(source: str) -> str:
    blocks = tuple((str(i), b) for i, b in enumerate(parse(source).blocks))
    builder = _Builder()
    document = Document("u", "n", "markdown", blocks, {}, frozenset())
    builder.add(document, source.encode())
    return "\n".join(c.text for c in builder.chunks)


@dataclass
class Checks:
    oracle: Oracle
    inputs: set[str] = field(default_factory=set)
    changes: Counter[str] = field(default_factory=Counter)
    generated: int = 0
    parsed: int = 0
    decisions: int = 0

    def compare(
        self, source: str, literals: list[str], markers: tuple[str, ...],
        *, fragment: str | None = None,
    ) -> Expected:
        self.inputs.add(source)
        self.parsed += 1
        expected = self.oracle(source, fragment)
        actual = ReadingDocument(source)
        data = source.encode()
        _, ranges = actual.markup()
        if fragment is not None:
            assert expected.html
            assert ranges == expected.ranges, (source, ranges, expected.ranges)
        for word in markers:
            encoded = word.encode()
            assert data.count(encoded) == 1, (source, word)
            start = data.index(encoded)
            visible = not any(a < start + len(encoded) and start < b for a, b in ranges)
            assert visible == (word in expected.text), (source, word, expected, ranges)
        cursor = 0
        for literal, image, (_, use, _) in zip(
            literals, expected.images, actual.images(), strict=True,
        ):
            assert use is not None
            raw = literal.encode()
            start = data.index(raw, cursor)
            cursor = start + len(raw)
            assert (use.start, use.end) == (start, cursor), (source, literal, use)
            assert (use.path, use.display_alt, use.visible) == (
                image.path, image.alt, image.visible,
            ), (source, image, use)
        return expected

    def refinement(
        self, label: str, source: str, candidate: str, *, accept: bool,
    ) -> None:
        assert source != candidate
        self.inputs.update((source, candidate))
        self.changes[label] += 1
        for protected in (False, True):
            for names in (None, ["A.png"]):
                self.decisions += 1
                ok = _preserves_document(source, candidate, names, protected=protected)
                assert ok == accept, (label, source, candidate, protected, names)

    def report(self, family: str, seed: int | None = None) -> None:
        print(
            family, "种子", seed, "生成次数", self.generated,
            "独立文稿", len(self.inputs),
            "独立树对照次数", self.parsed, "变换计数", dict(self.changes),
            "精修判定次数", self.decisions, flush=True,
        )
