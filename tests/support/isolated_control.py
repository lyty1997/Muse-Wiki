# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""将当前包投影到独立解释器，避免 -I 下的旧 editable 和父 venv 污染。"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sysconfig
import venv


def control_python(root: Path, *, host: bool = False) -> Path:
    venv.EnvBuilder(
        with_pip=False, system_site_packages=False, symlinks=True,
    ).create(root)
    executable = root / "bin" / "python"
    query = subprocess.check_output(  # noqa: S603
        [str(executable), "-I", "-c",
         "import sysconfig; print(sysconfig.get_path('purelib'))"],
        text=True,
    )
    site = Path(query.strip())
    package = site / "docrestore"
    shutil.copytree(
        Path(__file__).resolve().parents[2] / "backend" / "docrestore",
        package, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    if host:
        # host 还要导入 Pydantic 和 PyYAML。父解释器也可能是 venv，
        # system_site_packages=True 只能找到基础解释器的第三方库。
        paths = dict.fromkeys(sysconfig.get_path(key) for key in ("purelib", "platlib"))
        (site / "host-dependencies.pth").write_text(
            "".join(f"{path}\n" for path in paths), encoding="utf-8",
        )
    probe = subprocess.check_output(  # noqa: S603
        [str(executable), "-I", "-c",
         "import docrestore.supervisor.watchdog as w; print(w.__file__)"],
        text=True, env={"PATH": os.defpath},
    )
    assert Path(probe.strip()) == package / "supervisor" / "watchdog.py"
    return executable
