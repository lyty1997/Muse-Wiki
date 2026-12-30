# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""生成 #285 本机计时用两页照片、同像素主图的 MPO 和一页图像 PDF。"""

from __future__ import annotations

import argparse
import hashlib
from collections.abc import Iterator
from io import BytesIO
from pathlib import Path
from random import Random

from PIL import Image, ImageDraw, ImageFont

from tests.support.mpo_fixtures import FULL_HD, indexed_photo

FONT = Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc")
COUNTS = (14, 30)


def _jpeg(page: Image.Image) -> bytes:
    with BytesIO() as stream:
        page.save(stream, "JPEG", quality=90)
        return stream.getvalue()


def readings(number: int, count: int) -> Iterator[str]:
    rng = Random(269 + number)  # noqa: S311 — 只生成公开的确定性测试数值
    labels = ("冷却过程", "流量变化", "启动条件", "标注位置",
              "测试环境", "日常维护", "系统参数", "采样时间")
    for i in range(count):
        yield (
            f"{number}.{i+1:02d}  {rng.choice(labels)}　"
            f"单元 {rng.choice('ABCDEFGH')}{rng.randrange(100, 999)} 的测量结果为 "
            f"{rng.randrange(2300, 9300) / 100:.2f} mV，"
            f"采样频率 {rng.randint(12, 99)} Hz，"
            f"记录编号 {number * 10000 + rng.randrange(1200, 9000)}。"
        )


def draw_page(page: Image.Image, number: int, count: int, face: Path) -> None:
    def font(size: int) -> ImageFont.FreeTypeFont:
        return ImageFont.truetype(str(face), size, index=2)

    draw = ImageDraw.Draw(page)
    draw.text((180, 112), f"离线测试手册　模块 {number:02d}　设备运行记录",
              font=font(86), fill="#202e38")
    draw.line((180, 266, 3272, 266), fill="#3064a3", width=4)
    normal = font(54 if number == 1 else 43)
    for i, line in enumerate(readings(number, count)):
        draw.text((185, 316 + i * (2020 // count)), line, font=normal, fill="#151719")
    draw.text((175, 2450), f"合成样本  Page {number}   /   Test {number * 2051}",
              font=font(48), fill="#4e5356")


def generate(folder: Path, face: Path = FONT) -> None:
    folder.mkdir(mode=0o700)
    for subdir in ("photo", "mpo", "pdf"):
        (folder / subdir).mkdir()
    for number, count in enumerate(COUNTS, start=1):
        name = f"page{number}.JPG"
        with Image.new("RGB", (3488, 2624), "#f6f7f8") as page:
            draw_page(page, number, count, face)
            photo = _jpeg(page)
            with page.resize((1440, 1080)) as small:
                mpo = indexed_photo(photo, [(FULL_HD, _jpeg(small))])
            (folder / "photo" / name).write_bytes(photo)
            (folder / "mpo" / name).write_bytes(mpo)
            if number == 1:
                pdf = folder / "pdf" / "scan.pdf"
                page.save(pdf, "PDF", resolution=200, quality=90)
        with Image.open(BytesIO(photo)) as a, Image.open(BytesIO(mpo)) as b:
            assert a.tobytes() == b.tobytes()
            assert getattr(b, "n_frames", 0) == 2
        print(name, count, hashlib.sha256(photo).hexdigest())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="尚不存在的输出目录")
    parser.add_argument("--font", type=Path, default=FONT)
    options = parser.parse_args()
    generate(options.output, options.font)
