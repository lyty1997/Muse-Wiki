# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""用独立编码的 MP 索引标明 JPEG 主图和附图的用途，不依赖识别结果。"""

from io import BytesIO
from struct import pack

from PIL import Image

PRIMARY = 0xA0030000  # 代表图、父图
VGA = 0x40010001  # 从属大缩略图
FULL_HD = 0x40010002


def _jpeg(size: tuple[int, int], level: int) -> bytes:
    with Image.new("RGB", size, (level,) * 3) as image, BytesIO() as stream:
        image.save(stream, "JPEG")
        return stream.getvalue()


def mpo_photo(
    *additional: int, primary: int = PRIMARY, level: int = 180,
) -> bytes:
    """主图与附图亮度、尺寸不同，能核对实际被识别的一幅。"""
    count = 1 + len(additional)
    assert 2 <= count <= 3
    images = [_jpeg((96, 64), level)] + [_jpeg((24, 16), i) for i in range(count - 1)]
    frames = list(zip(additional, images[1:], strict=True))
    return indexed_photo(images[0], frames, primary)


def indexed_photo(
    main: bytes, attachments: list[tuple[int, bytes]], primary: int = PRIMARY,
) -> bytes:
    """为已编码的 JPEG 写入 MP 索引，保持主图压缩数据不变。"""
    count = 1 + len(attachments)
    assert 2 <= count <= 3
    # TIFF 头、三项 IFD 及结束偏移共 50 字节。MP 表的每个条目占 16 字节。
    header = (
        b"II*\0" + pack("<IH", 8, 3)
        + pack("<HHI4s", 0xB000, 7, 4, b"0100")
        + pack("<HHII", 0xB001, 4, 1, count)
        + pack("<HHIII", 0xB002, 7, count * 16, 50, 0)
    )
    marker = b"\xff\xe2" + pack(">H", 6 + len(header) + count * 16) + b"MPF\0"
    size = len(main) + len(marker) + len(header) + count * 16
    entries = pack("<IIIHH", primary, size, 0, 2, 3 if count == 3 else 0)
    offset = size - 2 - len(marker)  # 从首图 SOI 后 APP2 内的 TIFF 头起算。
    for kind, frame in attachments:
        entries += pack("<IIIHH", kind, len(frame), offset, 0, 0)
        offset += len(frame)
    return (main[:2] + marker + header + entries + main[2:]
            + b"".join(frame for _, frame in attachments))
