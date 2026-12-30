# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""独立导出只接收已通过下载交付检查的归档，不复制工作树。"""

import io
import os
import shutil
import tempfile
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from docrestore.storage.base import validate_key_syntax


@dataclass(frozen=True)
class ExportFolder:
    path: Path
    requested: Path
    identity: os.stat_result
    roots: tuple[Path, ...]

    @staticmethod
    def _outside(path: Path, roots: tuple[Path, ...]) -> None:
        for root in roots:
            if path.is_relative_to(root.resolve()):
                raise ValueError("受管目录会随任务清理")
            if root.exists() and any(
                p.exists() and root.samefile(p) for p in (path, *path.parents)
            ):
                raise ValueError("不能通过别名导出到受管根")

    @classmethod
    def select(cls, value: str, roots: tuple[Path, ...]) -> "ExportFolder":
        requested = Path(value)
        if not requested.is_absolute():
            raise ValueError("需要绝对路径")
        path = requested.resolve()
        cls._outside(path, roots)
        # 目录选择器允许在已有目录下指定一个新文件夹。
        path.mkdir(exist_ok=True, mode=0o700)
        if (requested.resolve(strict=True) != path
                or not os.access(path, os.W_OK | os.X_OK)):
            raise ValueError("导出目录不可用")
        return cls(path, requested, path.stat(), roots)

    def _check(self) -> None:
        if (self.requested.resolve(strict=True) != self.path
                or self.path.resolve(strict=True) != self.path
                or not os.path.samestat(self.identity, self.path.stat())):
            raise ValueError("导出目录已变更")
        self._outside(self.path, self.roots)

    @contextmanager
    def _parent(self) -> Iterator[Path]:
        self._check()
        if not Path("/proc/self/fd").is_dir():
            yield self.path
            return
        # Linux 下固定目录身份，复制中换掉父路径也不会把写入或清理转向别处。
        fd = os.open(self.path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_PATH)
        try:
            if not os.path.samestat(self.identity, os.fstat(fd)):
                raise ValueError("导出目录已变更")
            yield Path("/proc/self/fd") / str(fd)
        finally:
            os.close(fd)

    def publish(self, task_id: str, data: bytes, kind: str, docs: list[str]) -> None:
        if not task_id.isalnum() or kind not in ("markdown", "zip", "both"):
            raise ValueError("无效导出参数")
        name = f"docrestore_{task_id}"
        with self._parent() as parent, zipfile.ZipFile(io.BytesIO(data)) as archive:
            target = parent / name
            names = set(archive.namelist())
            if len(names) != len(archive.infolist()) or not docs or any(
                (Path(doc) / "document.md").as_posix() not in names for doc in docs
            ):
                raise ValueError("缺少分册")
            with tempfile.TemporaryDirectory(dir=parent, prefix=".export-") as tmp:
                stage = Path(tmp)
                if kind != "zip":
                    for entry in archive.infolist():
                        validate_key_syntax(f"outputs/{entry.filename}")
                        dest = stage / entry.filename
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        with archive.open(entry) as src, dest.open("xb") as out:
                            shutil.copyfileobj(src, out)
                if kind != "markdown":
                    with (stage / f"{name}.zip").open("xb") as out:
                        out.write(data)
                self._check()
                # POSIX rename 允许覆盖已有空目录，先独占创建，Windows 自带拒覆盖。
                if os.name == "posix":
                    target.mkdir(mode=0o700)
                stage.rename(target)
