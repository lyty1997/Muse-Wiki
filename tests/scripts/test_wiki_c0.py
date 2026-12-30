# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""以合成的结构样本核对封存边界，不生成实际金标。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from scripts import wiki_c0 as c0


def anchor(doc: int, role: str = "依据") -> c0.Anchor:
    quote = c0.source(1, doc)
    return c0.Anchor.model_validate({
        "doc": doc, "start": 0, "end": len(quote.encode()), "quote": quote,
        "role": role, "attachment": c0.FIGURES.get(doc),
    })


def label(case: str, *anchors: c0.Anchor, image: int | None = None) -> c0.Label:
    text = c0.source(1, 1).split("，")[0]
    return c0.Label(
        family=1, cell=["精查", "图文" if image else "文本", "限域", case],
        question=text, image=image, resolution=None,
        reviews=[c0.Review(reviewer=who, anchors=list(anchors), reason=text,
                           refuse=case in c0.NEGATIVES) for who in ("aa", "bb")],
    )


def check(item: c0.Label) -> None:
    item.check(1, tuple(item.cell))


def test_multimodal_controls() -> None:
    check(label("同图异文", anchor(23), anchor(25), image=1))
    check(label("同注异图", anchor(24), image=2))
    check(label("缺件", anchor(26, "缺件"), image=3))
    check(label("共现绕行", anchor(28, "反证"), image=4))
    assert len({c0.figure(i, j) for i in (1, 2) for j in range(1, 5)}) == 8
    with pytest.raises(ValueError, match="模态"):
        check(label("缺件", anchor(26, "缺件"), image=1))
    with pytest.raises(ValueError, match="图像依据"):
        check(label("同注异图", anchor(24), image=1))
    with pytest.raises(ValueError, match="归属"):
        check(label("同注异图", anchor(24).model_copy(update={"attachment": 1})))
    with pytest.raises(ValueError, match="语境"):
        check(label("同句异义", anchor(23)))
    with pytest.raises(ValueError, match="异文"):
        check(label("同图异文", anchor(23)))


def test_independent_review() -> None:
    item = label("同句异义", anchor(21))
    check(item)
    item.reviews[1] = item.reviews[0]
    with pytest.raises(ValueError, match="复核人"):
        check(item)
    item.reviews[1] = label("同句异义", anchor(22)).reviews[1]
    with pytest.raises(ValueError, match="裁决"):
        check(item)
    result = item.reviews[0].model_copy(update={"reviewer": "cc"})
    check(item.model_copy(update={"resolution": result}))


def test_denominators_and_offsets() -> None:
    check(label("跨来源", anchor(1), anchor(50)))
    with pytest.raises(ValueError, match="越界"):
        check(label("跨来源", anchor(1), anchor(51)))
    with pytest.raises(ValueError, match="跨来源"):
        check(label("跨来源", anchor(1)))
    with pytest.raises(ValueError, match="重复锚点"):
        check(label("同句异义", anchor(21), anchor(21)))
    with pytest.raises(ValueError, match="反证"):
        check(label("反证", anchor(21), anchor(27)))
    bad = anchor(21)
    short = bad.quote[:-1]
    offset = len(short.encode()) - len(bad.quote.encode())
    with pytest.raises(ValueError, match="回读"):
        check(label("同句异义", bad.model_copy(update={"end": offset, "quote": short})))
    with pytest.raises(ValueError, match="回读"):
        check(label("同句异义", bad.model_copy(update={"end": len(bad.quote)})))


def test_private_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "trial"
    monkeypatch.setattr(c0, "corpus", lambda *a, **kw: "fixture")
    spec = c0.plan(root, create=True)
    assert len(set().union(*spec.partitions.values())) == 900
    assert spec == c0.plan(root, create=False)
    with pytest.raises(FileExistsError):
        c0.plan(root, create=True)
    spec.partitions["blind"][0] = spec.partitions["dev"][2]
    (root / "plan.json").write_bytes(c0.line(spec.model_dump()))
    with pytest.raises(ValueError, match="重叠"):
        c0.plan(root, create=False)


def test_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
             capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "trial"
    monkeypatch.setattr(c0, "corpus", lambda *a, **kw: "fixture")
    monkeypatch.setattr(c0, "CELLS", [("精查", "文本", "限域", "同句异义")])
    monkeypatch.setattr(sys, "argv", ["c0", "prepare", str(root)])
    assert c0.main() == 0
    raw = (root / "plan.json").read_bytes()
    spec = c0.Plan.model_validate_json(raw)
    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", ["c0", "seal", str(root)])
    assert c0.main() == 1
    sys.argv.extend(["--expected", c0.digest(raw)])
    assert c0.main() == 1
    assert not (root / "sealed.json").exists()
    for part, (family,) in spec.partitions.items():
        item = label("同句异义", anchor(21))
        quote = c0.source(family, 21)
        for vote in item.reviews:
            vote.anchors[0] = vote.anchors[0].model_copy(
                update={"quote": quote, "end": len(quote.encode())})
        row = item.model_dump()
        row["family"] = family
        (root / part / "labels.jsonl").write_bytes(c0.line(row))
    assert c0.main() == 0
    assert c0.main() == 1
    sealed = c0.digest((root / "sealed.json").read_bytes())
    sys.argv[1] = "recheck"
    sys.argv.extend(["--sealed", sealed])
    assert c0.main() == 0
    original = root / "blind" / "labels.jsonl"
    original.write_bytes(original.read_bytes().replace(b'"aa"', b'"cc"'))
    assert c0.main() == 1
    result = capsys.readouterr()
    assert quote not in result.out + result.err
    assert str(root) not in result.err


def test_regenerate_and_detect_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(c0, "FAMILIES", range(1, 3))
    expected = c0.corpus(tmp_path, create=True)
    assert c0.corpus(tmp_path, create=False) == expected
    missing = tmp_path / "images/2-3.png"
    missing.write_bytes(c0.figure(2, 3))
    with pytest.raises(ValueError, match="缺件"):
        c0.corpus(tmp_path, create=False)
    (tmp_path / "sources.jsonl").write_bytes(b"")
    with pytest.raises(ValueError, match="输入"):
        c0.corpus(tmp_path, create=False)
    (tmp_path / "images/1-1.png").write_bytes(c0.figure(1, 2))
    with pytest.raises(ValueError, match="图片"):
        c0.corpus(tmp_path, create=False)
