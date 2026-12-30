# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Linux 冻结输入。只允许对可重复生成的合成页使用以下摘要。"""

import hashlib

# 锚点按页拼接两个小写文件摘要后取 SHA-256。其余用 photos.fingerprint。
FROZEN = {
    "measure-50": "3ea18ccb9ebb5d7520b4493216d6fc065898f22bf628c34216df1ad7958819ee",
    "measure-100": "a18caa6430404270bdc89db6df2e1a28b4cfd21e0d9c2f6414f600cff88a17be",
    "measure-100-48": (
        "71a02ff78973b9a74a69b265f34c29534a6b11df932aa37a69fdf9ebe1f02603"
    ),
    "measure-100-48-edit": (
        "73fb8ecc3dc5fd03353bfcf5f63aba4202d841cd3729cb16385624e9c2590979"
    ),
    "calibrate-5": "72cea74d875fded500026476f012cb5aafde63f3258355a9db244545ae3d8b11",
    "short-2": "5535a7bc95856300340722735c7f081b179d218ede8ede8700623f2b298313d2",
    "local-22": "6fac9883987beee71bb00d84c5508c00cb1205a1344f5d8885d31b729934fe37",
    "local-edit-22": "a3167271719e29dc7fc44ff661a8e021ba9d5b42b1de1734fd302a9fb5451edb",
    "plain-2": "dcbb128e84101f1ae5b5bafa5baf2db014cb1b037dd785e9adc95cad45784366",
    "plain-edit-2": "9ff760f3d89bfce4e118b369e66590bad5c476856140c51c167e25cd73332de4",
    "plain-22": "ada038099f76aa13aa8025eca3fb6bfaf940bc8957e7e0ee093c859a7bd862d4",
    "plain-edit-22": "4c68c5257cdf33aea2cb63dbd64a27c985d4ae8c8f57f7271248152ab24112e1",
    "remote-14": "3268326e4b2c879084a9835e4e4a21deed279595cc33fa67491b749b63a02f1f",
    "cached-2": "4ceef16accc69ae6cf21a0e55abf57c880e8cd41a403f0ae0346a5b59353ee1c",
    "anchor": "b24a7e9752f5b8e41d1eaca177cb4d2a224db5b7e0f63d7e0bdfc6ae73a38da3",
}


def sources(case: str) -> list[str]:
    if case in ("Q0", "Q1"):
        return ["anchor"]
    if case in ("Q2", "Q7-", "Q7+"):
        return ["measure-50"]
    if case == "Q3":
        return ["measure-100"]
    if case in ("Q4", "Q5", "Q6"):
        return ["measure-100-48-edit" if case == "Q6" else "measure-100-48"]
    if case in ("Q8a", "Q8b"):
        return ["measure-50", "short-2", "anchor"]
    if case.startswith("M"):
        a = "local-edit-22" if case == "M5" else "local-22"
        return [a, "plain-2", "remote-14", "cached-2"]
    size, state = case[1:].split("-")
    first = "plain-" + ("edit-" if state == "edit" else "") + size.split("+")[0]
    return [first, "local-22", "remote-14"] if "+" in size else [first]


def source_digest(groups: list[str]) -> str:
    """按清单顺序拼接各册的实际输入摘要，与该格的独立期望进行比较。"""
    return hashlib.sha256("".join(groups).encode("ascii")).hexdigest()


def expected_digest(case: str) -> str:
    return source_digest([FROZEN[k] for k in sources(case)])
