# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""由绘制前的文字与原图坐标生成同场景的两个分辨率，独立于生产裁剪。"""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from random import Random
from typing import Literal

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from tests.recovery.photos import FONT

Source = Literal[
    "measure", "calibrate", "short", "probe", "local", "plain", "remote", "cached",
]
Box = tuple[int, int, int, int]
Point = tuple[int, int]
SEEDS: dict[Source, int] = {
    "measure": 29801, "calibrate": 29802, "short": 29803, "probe": 29804,
    "local": 29805, "plain": 29806, "remote": 29807, "cached": 29808,
}
_TITLES = {
    "measure": "仪表巡检", "calibrate": "管路调试",
    "short": "流量交接", "probe": "采样复验",
    "local": "配线检查", "plain": "温度记录",
    "remote": "分区巡检", "cached": "照明记录",
}
CHANGES: dict[Source, int] = {"measure": 51, "local": 11, "plain": 1}
_NORMAL = ((0, 0), (4000, 0), (4000, 3000), (0, 3000))
_TILT = ((270, 260), (3790, 327), (3740, 2710), (220, 2643))
_PERSPECTIVE = ((304, 382), (3650, 263), (3820, 2692), (190, 2550))


@dataclass(frozen=True)
class Photo:
    number: int
    name: str
    title: str
    lines: tuple[str, ...]
    footer: str
    quad: tuple[Point, ...]
    manual: Box | None
    scale: int


def scene(group: Source, page: int, mp: int, *, changed: bool = False) -> Photo:
    if not 1 <= page <= 100 or mp not in (12, 48):
        raise ValueError("页序或分辨率超出专项输入范围")
    if changed and CHANGES.get(group) != page:
        raise ValueError("局部失效页与输入集不匹配")
    factor = 1 if mp == 12 else 2
    seed = SEEDS[group] * 1000 + page + (300 if changed else 0)
    rng = Random(seed)  # noqa: S311 — 仅合成固定输入
    regions = ("冷却", "供电", "屏蔽", "低温", "预热", "室内", "高压", "运行")
    lines = tuple(
        f"{region}区 {seed * 10 + index}  "
        f"测量电压 {rng.randint(120, 950)} mV  "
        f"采样频率 {rng.randint(33, 86)} Hz"
        for index, region in enumerate(rng.sample(regions, 4))
    )
    # 不同来源同时改变版式、字面内容与数值，近重复不跨校准集与验收集。
    if group == "calibrate":
        lines = tuple(
            f"传感器 {seed * 10 + index}  "
            f"运行时间 {rng.randint(100, 908)} ms  "
            f"通过电流 {rng.randint(10, 96)} mA"
            for index in range(4)
        )
    corners = {2: _TILT, 4: _PERSPECTIVE}.get(page % 5, _NORMAL)
    quad = tuple((x * factor, y * factor) for x, y in corners)
    manual = (
        (104 * factor, 80 * factor, 3896 * factor, 2920 * factor)
        if page % 5 == 0 else None
    )
    return Photo(
        page, f"p{page:03d}.jpg", f"{_TITLES[group]}   {seed}",
        lines, f"Page {page}   Log {seed}", quad, manual, factor,
    )


def render(group: Source, photo: Photo, output: Path) -> None:
    scale = photo.scale
    w, h = 4000 * scale, 3000 * scale
    offset = 710 if group == "calibrate" else 410
    with Image.new("RGB", (w, h), "#fbfaf6") as sheet:
        draw = ImageDraw.Draw(sheet)
        for y in range(0, h, 128 * scale):
            draw.line((0, y, w, y), fill="#f7f7f6", width=scale)
        for text, y, size in (
            (photo.title, 260, 120),
            *((line, 800 + 379 * i, 85) for i, line in enumerate(photo.lines)),
            (photo.footer, 2600, 78),
        ):
            font = ImageFont.truetype(str(FONT), size * scale, index=2)
            bounds = draw.textbbox((offset * scale, y * scale), text, font=font)
            if bounds[2] > w - 180 * scale:
                raise ValueError("正文超出预标版心")
            draw.text((offset * scale, y * scale), text, font=font, fill="#152332")
        if photo.quad[0] == (0, 0):
            sheet.save(output, quality=90)
            return
        transform = cv2.getPerspectiveTransform(
            np.asarray(_NORMAL, dtype=np.float32) * scale,
            np.asarray(photo.quad, dtype=np.float32),
        )
        framed = cv2.warpPerspective(
            np.asarray(sheet), transform, (w, h), borderValue=(49, 54, 56),
        )
    with Image.fromarray(framed) as image:
        image.save(output, quality=90)


def generate(
    dest: Path, group: Source, pages: int, mp: int, *, changed: bool = False,
) -> list[Photo]:
    if not 1 <= pages <= 100 or changed and pages < CHANGES.get(group, 101):
        raise ValueError("合成组页数无效")
    dest.mkdir(mode=0o700)
    photos = [
        scene(group, n, mp, changed=changed and n == CHANGES[group])
        for n in range(1, pages + 1)
    ]
    for photo in photos:
        render(group, photo, dest / photo.name)
    return photos


def fingerprint(root: Path, photos: list[Photo]) -> str:
    digest = hashlib.sha256()
    for photo in photos:
        digest.update(json.dumps(asdict(photo), sort_keys=True).encode())
        with (root / photo.name).open("rb") as stream:
            digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--source", choices=list(SEEDS), default="measure")
    parser.add_argument(
        "--pages", type=int, choices=[2, 5, 14, 22, 50, 100], required=True,
    )
    parser.add_argument("--mp", type=int, choices=[12, 48], required=True)
    parser.add_argument("--changed", action="store_true")
    args = parser.parse_args()
    generated = generate(
        args.directory, args.source, args.pages, args.mp, changed=args.changed,
    )
    print(fingerprint(args.directory, generated))
