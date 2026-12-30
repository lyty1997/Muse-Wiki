# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""上传、服务器选图、手动框选与 OCR 共用的照片格式。"""

import hashlib
from pathlib import Path

from PIL import Image, UnidentifiedImageError
from PIL.MpoImagePlugin import MpoImageFile

PHOTO_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff"})
_MP_THUMBNAILS = frozenset({
    "Large Thumbnail (VGA Equivalent)", "Large Thumbnail (Full HD Equivalent)",
})


def preview_key(name: str) -> str:
    """按分册内实际页名核对登记，不向任务库写入文件名明文。"""
    return hashlib.sha256(name.encode("utf-8", "surrogateescape")).hexdigest()


def is_page_filename(name: str) -> bool:
    """页标识必须是一个文件名；文件名中间的连续点属于原名。"""
    return bool(
        name and name not in {".", ".."} and "/" not in name
        and "\\" not in name and "\x00" not in name
    )


def scan_images(image_dir: Path) -> list[Path]:
    """按稳定页序列出直接位于该目录的所有支持照片。"""
    return sorted(
        path for path in image_dir.iterdir()
        if path.suffix.lower() in PHOTO_SUFFIXES and path.is_file()
    )


def is_single_photo_mpo(image: Image.Image) -> bool:
    """仅认可 MP 索引明确标识的首幅主图和从属大缩略图，不靠尺寸或后缀猜测。"""
    if not isinstance(image, MpoImageFile) or image.mpinfo is None:
        return False
    # CIPA DC-007 的 MP Entry 表。Pillow 已解析每一项的类型与依赖标志。
    entries = image.mpinfo.get(0xB002, ())
    if len(entries) != image.n_frames or len(entries) < 2:
        return False
    primary, *others = (entry["Attribute"] for entry in entries)
    return (
        primary["MPType"] == "Baseline MP Primary Image"
        and primary["DependentParentImageFlag"] is True
        and primary["DependentChildImageFlag"] is False
        and all(
            part["MPType"] in _MP_THUMBNAILS
            and part["DependentChildImageFlag"] is True
            and part["DependentParentImageFlag"] is False
            and part["RepresentativeImageFlag"] is False
            for part in others
        )
    )


def validate_single_page_images(images: list[Path]) -> None:
    """每个文件只能有一页正文，主图自带的预览不另计页。"""
    for index, path in enumerate(images, start=1):
        if len(path.name.splitlines()) != 1 or "-->" in path.name:
            raise ValueError("页标文件名含换行或注释结束符，请更名后重试")
        try:
            with Image.open(path) as image:
                if getattr(image, "n_frames", 1) == 1 or is_single_photo_mpo(image):
                    continue
                if image.format == "MPO":
                    raise ValueError(
                        f"所选第 {index} 张照片（MPO）含多幅图，"
                        "无法确认附图均为缩略图。"
                        "请核对内容，将每页另存为一张普通 JPEG 或 PNG 后重试。",
                    )
                raise ValueError(
                    f"单个 {image.format} 含多页，请先拆为逐页图片以保留全部页面",
                )
        except UnidentifiedImageError as exc:
            # 其他解码器支持的单页照片仍由原解码路径校验，TIFF 必须能核验页数。
            if path.suffix.lower() in {".tif", ".tiff"}:
                raise ValueError("无法读取 TIFF 页数，请检查输入图片") from exc
        except OSError as exc:
            raise ValueError("无法读取图片页数，请检查输入图片") from exc
