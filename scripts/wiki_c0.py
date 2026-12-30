# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""C0 保管人离线工具。生成输入和空白题单，绝不根据检索结果推导金标。"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
from itertools import product
from pathlib import Path
from secrets import SystemRandom
from typing import Literal

from PIL import Image, ImageDraw
from pydantic import BaseModel, ConfigDict, Field

VERSION = "C0-v1"
SEED = 20501
FAMILIES = range(1, 1001)
PARTS = ("dev", "blind", "reserve")
TASKS = ("积累", "精查", "跨文档", "Agent", "理解")
MODES = ("文本", "图片", "图文")
SCOPES = ("全库", "限域")
CASES = ("同句异义", "同注异图", "同图异文", "反证", "跨来源",
         "聚类", "待审图层", "批次撤销", "缺件", "共现绕行")
CELLS = tuple(product(TASKS, MODES, SCOPES, CASES))
FIGURES = {23: 1, 24: 2, 25: 1}
NEGATIVES = ("缺件", "共现绕行")
RULES = Path(__file__).resolve().parents[1] / "docs/zh/wiki-rag-verification.md"
BUDGET = "77348f8dcbfc2675ee145df4fd854b78cd836db9eecc885a06266b9fb75f9b21"


def line(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":")) + "\n").encode()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def figure(family: int, number: int) -> bytes:
    """用柱高编码家族与曲线，避免不同家族引用同一张图。"""
    image = Image.new("RGB", (256, 160), "white")
    draw = ImageDraw.Draw(image)
    for x, value in enumerate(f"{family:04d}{number}"):
        left = 10 + x * 48
        draw.rectangle((left, 130 - int(value) * 12, left + 32, 150), fill="navy")
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def source(family: int, doc: int) -> str:
    """一个家族包含相关来源和干扰项，篇号固定，不依赖分块器。"""
    code = f"{family:04d}-{doc:03d}"
    raw = hashlib.sha256(f"{SEED}/{code}".encode()).digest()
    values = "、".join(str(x) for x in raw[:8])
    topic = ("轴温", "转速", "振幅", "功率")[raw[8] % 4]
    unit = {"轴温": "℃", "转速": "rpm", "振幅": "μm", "功率": "W"}[topic]
    detail = {
        21: "输水管道的阀门已关闭。当前流量为零。",
        22: "网络交换机已离线。当前流量为零。",
        23: f"![首轮变化](images/{family}-1.png)",
        24: f"![首轮变化](images/{family}-2.png)",
        25: f"![复审引用](images/{family}-1.png)",
        26: f"![附件未交付](images/{family}-3.png)",
        27: "勘误：本组第 21 份记录的阀门未完全关闭，流量计失效。",
        28: "网络机柜位于输水站。两套设备不共享控制器。",
    }.get(doc, "")
    if 1 <= doc <= 20 or 31 <= doc <= 40:
        station = "东站" if doc <= 20 else "西站"
        alias = "主机" if doc <= 10 else "主设备"
        detail = f"{station}第 {(doc - 1) % 10 + 1} 号{alias}，各站独立编号。"
    return f"设备组 {code}，{topic}连续八次采样（{unit}）为 {values}。{detail}"


def controls(family: int) -> bytes:
    """图审核用独立输入，不向正文注入建议或答案。"""
    pairs = [[i, i + 10] for i in range(1, 11)]
    pairs += [[i, i + 30] for i in range(1, 11)]
    return line({"family": family, "pairs": pairs, "mentions": list(range(1, 11)),
                 "cooccurrence": [[21, 28], [28, 22]], "pending": [[21, 22]],
                 "out_of_scope": [[21, 51], [51, 22]], "undo": pairs[:10]})


def corpus(folder: Path, *, create: bool) -> str:
    """流式写入或逐字节复核，图片不增加预计片段数。"""
    fingerprint = hashlib.sha256()
    images = folder / "images"
    if create:
        images.mkdir()
    with (folder / "sources.jsonl").open("xb" if create else "rb") as stream:
        for family in FAMILIES:
            for number in (1, 2):
                image = figure(family, number)
                path = images / f"{family}-{number}.png"
                if create:
                    with path.open("xb") as output:
                        output.write(image)
                elif path.read_bytes() != image:
                    raise ValueError("图片与预登记不符")
                fingerprint.update(hashlib.sha256(image).digest())
            if (images / f"{family}-3.png").exists():
                raise ValueError("缺件样本被补图")
            for doc in range(1, 101):
                row = line({"family": family, "doc": doc, "revision": 1,
                            "text": source(family, doc)})
                if create:
                    stream.write(row)
                elif stream.readline() != row:
                    raise ValueError("输入与预登记不符")
                fingerprint.update(row)
        if not create and stream.read(1):
            raise ValueError("多余输入")
    return fingerprint.hexdigest()


class Model(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class Plan(Model):
    version: str
    seed: int
    corpus: str
    budget: str
    controls: str
    partitions: dict[str, list[int]]


def plan(root: Path, *, create: bool) -> Plan:
    """分区由私有分配表重放。盲题与金标不会随公共语料生成。"""
    path = root / "plan.json"
    if create:
        root.mkdir(mode=0o700)
        (root / "public").mkdir()
        order = list(FAMILIES)
        SystemRandom().shuffle(order)
        width = len(CELLS)
        parts = {p: order[i * width:(i + 1) * width] for i, p in enumerate(PARTS)}
    else:
        parts = Plan.model_validate_json(path.read_bytes()).partitions
        ids = [n for ns in parts.values() for n in ns]
        if (set(parts) != set(PARTS) or any(len(ns) != len(CELLS) for ns in parts.values())
                or len(ids) != len(set(ids)) or not set(ids) <= set(FAMILIES)):
            raise ValueError("分区不完整或家族重叠")
    rules = RULES.read_text("utf8").split("## 2. 评测清单\n")[1].split("\n### 2.4 ")[0]
    if digest(rules.encode()) != BUDGET:
        raise ValueError("预算版本不符")
    scenarios = b"".join(controls(n) for n in FAMILIES)
    control_file = root / "controls.jsonl"
    if create:
        control_file.write_bytes(scenarios)
    elif control_file.read_bytes() != scenarios:
        raise ValueError("审核样本改变")
    result = Plan(version=VERSION, seed=SEED, partitions=parts,
                  controls=digest(scenarios + line(CELLS)),
                  corpus=corpus(root / "public", create=create),
                  budget=BUDGET)
    payload = line(result.model_dump())
    if create:
        path.write_bytes(payload)
        for part in PARTS:
            folder = root / part
            folder.mkdir(mode=0o700)
            with (folder / "labels.jsonl").open("xb") as out:
                for family, cell in zip(parts[part], CELLS, strict=True):
                    out.write(line({"family": family, "cell": cell, "question": "",
                                    "image": None, "reviews": [], "resolution": None}))
    elif path.read_bytes() != payload:
        raise ValueError("规则或输入摘要改变")
    return result


class Anchor(Model):
    doc: int = Field(ge=1, le=100)
    start: int = Field(ge=0)
    end: int
    quote: str = Field(min_length=1)
    role: Literal["依据", "反证", "缺件"]
    attachment: int | None = None


class Review(Model):
    reviewer: str = Field(pattern=r"^[a-z0-9_-]{2,32}$")
    anchors: list[Anchor] = Field(min_length=1)
    reason: str = Field(pattern=r"\S")
    refuse: bool


class Label(Model):
    family: int
    cell: list[str]
    question: str
    image: int | None
    reviews: list[Review] = Field(min_length=2, max_length=2)
    resolution: Review | None

    def check(self, family: int, cell: tuple[str, ...]) -> None:
        _, mode, scope, case = cell
        if self.family != family or tuple(self.cell) != cell:
            raise ValueError("题单错位")
        allowed = (3, 4) if case in NEGATIVES else (1, 2)
        valid_image = self.image is None if mode == "文本" else self.image in allowed
        if bool(self.question.strip()) != (mode != "图片") or not valid_image:
            raise ValueError("查询模态错误")
        a, b = self.reviews
        differ = (a.refuse, set(a.anchors)) != (b.refuse, set(b.anchors))
        if differ != (self.resolution is not None):
            raise ValueError("裁决与分歧不符")
        votes = [a, b] + ([self.resolution] if self.resolution else [])
        if len({v.reviewer for v in votes}) != len(votes):
            raise ValueError("复核人重复")
        for vote in votes:
            if len(set(vote.anchors)) != len(vote.anchors):
                raise ValueError("重复锚点")
            for anchor in vote.anchors:
                check_anchor(anchor, family, scope)
        gold = self.resolution or a
        if case == "同句异义" and not any(
            x.doc in (21, 22) and x.role == "依据" for x in gold.anchors
        ):
            raise ValueError("缺少同句语境")
        if case == "同图异文" and not {23, 25} <= {
            x.doc for x in gold.anchors if x.attachment == 1
        }:
            raise ValueError("缺少异文对照")
        if case == "反证" and not {(21, "依据"), (27, "反证")} <= {
            (x.doc, x.role) for x in gold.anchors
        }:
            raise ValueError("缺少勘误反证")
        roles = {x.role for x in gold.anchors}
        if (gold.refuse != (case in NEGATIVES)
                or ("依据" in roles) == gold.refuse
                or (case == "缺件" and "缺件" not in roles)
                or (case in ("共现绕行", "反证") and "反证" not in roles)):
            raise ValueError("金标分母或反证不完整")
        if (case == "跨来源" or cell[0] == "跨文档") and not gold.refuse:
            if len({x.doc for x in gold.anchors if x.role == "依据"}) < 2:
                raise ValueError("跨来源缺少第二份依据")
        if not gold.refuse and (mode != "文本" or case in ("同图异文", "同注异图")) and not any(
            x.attachment and x.role == "依据" and self.image in (None, x.attachment)
            for x in gold.anchors
        ):
            raise ValueError("缺少图像依据")


def check_anchor(anchor: Anchor, family: int, scope: str) -> None:
    if scope == "限域" and anchor.doc > 50:
        raise ValueError("锚点越界")
    data = source(family, anchor.doc).encode()
    if (not 0 <= anchor.start < anchor.end <= len(data) or not anchor.quote.strip() or
            data[anchor.start:anchor.end] != anchor.quote.encode()):
        raise ValueError("原文无法回读")
    if anchor.attachment is not None and (
        FIGURES.get(anchor.doc) != anchor.attachment
        or f"(images/{family}-{anchor.attachment}.png)" not in anchor.quote
    ):
        raise ValueError("附件归属错误")
    if anchor.role == "缺件" and (anchor.doc != 26 or f"(images/{family}-3.png)" not in anchor.quote):
        raise ValueError("缺件位置错误")


class InvalidRow(ValueError):
    """仅标明私有题单行号，不回显输入。"""


def audit(path: Path, families: list[int]) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for index, (family, cell) in enumerate(zip(families, CELLS, strict=True), 1):
            row = stream.readline()
            try:
                label = Label.model_validate_json(row)
                label.check(family, cell)
            except ValueError as exc:
                raise InvalidRow(f"第 {index} 行未通过标注检查") from exc
            result.update(row)
            if label.image is not None:
                result.update(figure(family, label.image))
        if stream.read(1):
            raise ValueError("多余题目")
    return result.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "verify", "seal", "recheck"])
    parser.add_argument("directory", type=Path)
    parser.add_argument("--expected", help="保管人另存的初始清单摘要")
    parser.add_argument("--sealed", help="保管人另存的封存摘要")
    args = parser.parse_args()
    root: Path = args.directory
    try:
        spec = plan(root, create=args.action == "prepare")
        identifier = digest(line(spec.model_dump()))
        if args.action != "prepare" and args.expected != identifier:
            raise ValueError("初始摘要不匹配")
        summary = {"plan": identifier, "corpus": spec.corpus, "budget": spec.budget}
        if args.action in ("seal", "recheck"):
            for part in PARTS:
                try:
                    summary[part] = audit(root / part / "labels.jsonl", spec.partitions[part])
                except InvalidRow as exc:
                    print(f"{part} {exc}", file=sys.stderr)
                    return 1
            payload = line(summary)
            target = root / "sealed.json"
            if args.action == "seal":
                with target.open("xb") as output:
                    output.write(payload)
            elif target.read_bytes() != payload or args.sealed != digest(payload):
                raise ValueError("封存摘要不匹配")
            summary["sealed"] = digest(payload)
        print(line(summary).decode().strip())
    except (ValueError, OSError, IndexError) as exc:
        # 解析错误可能附带盲题、金标或本地路径。
        print(f"C0 {args.action} 失败，未核准（{type(exc).__name__}）", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
