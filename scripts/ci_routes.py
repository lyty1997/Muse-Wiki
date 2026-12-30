# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""在实际检出的合并树上决定附加门禁。标准输出只写固定的 Actions 输出键值。"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Iterable

GATES = frozenset({"backend", "frontend", "mobile", "android", "diagrams"})
CONTROL = {
    "scripts/ci_routes.py",
    "scripts/check_quality.sh",
    "scripts/check_quality.py",
    "scripts/check_diagrams.sh",
}

# 只放行已核实不参与 Expo 配置、自动链接和原生代码生成的路径。
# 不能按 *.ts 放行 app.config.ts，也不能按目录放行所有原生模块文件。
MOBILE_JS_ONLY = {
    "mobile/App.tsx",
    "mobile/README.md",
    "mobile/modules/docrestore-platform/index.ts",
    "mobile/modules/docrestore-platform/src/contracts.ts",
    "mobile/modules/docrestore-platform/src/DocRestorePlatformModule.ts",
}


def routes(paths: Iterable[str]) -> frozenset[str]:
    selected: set[str] = set()
    seen = False
    for path in paths:
        seen = True
        if path in CONTROL:
            return GATES
        if path.startswith(("backend/", "tests/", "scripts/", "test_images/")) or path == "pyproject.toml":
            selected.add("backend")
        elif path.startswith("frontend/"):
            selected.add("frontend")
            # Python 隐私测试使用 Web 锁定的实际 GFM / math 解析器。
            if path in {"frontend/package.json", "frontend/package-lock.json", "frontend/.npmrc"}:
                selected.add("backend")
        elif path.startswith("mobile/"):
            selected.add("mobile")
            if path not in MOBILE_JS_ONLY and not re.fullmatch(r"mobile/tests/[\w.-]+\.test\.tsx?", path):
                selected.add("android")
        elif path.startswith("docs/"):
            selected.add("diagrams")
        elif path not in {"README.md", "README.en.md", "AGENTS.md", "CLAUDE.md"}:
            return GATES
    return frozenset(selected) if seen else GATES


def changed_gates(base: str) -> frozenset[str]:
    if not re.fullmatch("[0-9a-f]{40}", base) or base == "0" * 40:
        print("无可用基线，执行全量门禁", file=sys.stderr)
        return GATES
    try:
        # 不做改名推断，两侧路径都要覆盖。NUL 分隔支持含空格、换行的文件名。
        changed = subprocess.check_output([
            "git", "diff", "--name-only", "--no-renames", "-z",
            "--ignore-submodules=none", base, "HEAD", "--",
        ])
    except (OSError, subprocess.CalledProcessError):
        print("无法读取提交差异，执行全量门禁", file=sys.stderr)
        return GATES
    return routes(os.fsdecode(p) for p in changed.split(b"\0") if p)


if __name__ == "__main__":
    gates = changed_gates(os.environ.get("BASE_SHA", ""))
    print("附加门禁", sorted(gates), file=sys.stderr)
    for gate in sorted(GATES):
        print(f"{gate}={str(gate in gates).lower()}")
