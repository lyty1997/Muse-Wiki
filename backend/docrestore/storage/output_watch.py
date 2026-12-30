# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""批量回收期间观察本地工作根的目录项绑定。无法监听时不复用路径判断。"""

from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path

# Linux inotify.h。移入或新建可能引入链接，单纯移除不改变直接路径的词法落点。
_IN_MOVED_TO = 0x00000080
_IN_CREATE = 0x00000100
_IN_DELETE_SELF = 0x00000400
_IN_MOVE_SELF = 0x00000800
_IN_ONLYDIR = 0x01000000
_IN_DONT_FOLLOW = 0x02000000
_MASK = (_IN_MOVED_TO | _IN_CREATE | _IN_DELETE_SELF | _IN_MOVE_SELF
         | _IN_ONLYDIR | _IN_DONT_FOLLOW)


def _local_root(root: Path) -> os.stat_result | None:
    """远端文件系统可能漏报其他主机修改，只接受明确的本地设备。"""
    info = root.lstat()
    device = info.st_dev
    key = f"{os.major(device)}:{os.minor(device)}".encode()
    with Path("/proc/self/mountinfo").open("rb") as mounts:
        for line in mounts:
            fields, _, options = line.partition(b" - ")
            fs = options.partition(b" ")[0]
            if fields.split()[2:3] == [key] and fs in {
                b"ext4", b"xfs", b"btrfs", b"tmpfs", b"overlay",
            }:
                return info
    return None


class OutputWatch:
    """一次性观察器。安装、解析在同一工作线程完成，离开批次必须关闭。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._fd = -1
        self._parents: set[Path] = set()
        self._root_info: os.stat_result | None = None

    def open(self) -> bool:
        if sys.platform != "linux":
            return False
        try:
            self._root_info = _local_root(self.root)
            if self._root_info is None:
                return False
            libc = ctypes.CDLL(None, use_errno=True)
            self._add = libc.inotify_add_watch
            self._add.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
            self._fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
            return self._fd >= 0 and self._watch(self.root)
        except (OSError, AttributeError):
            return False

    def _watch(self, folder: Path) -> bool:
        if folder in self._parents:
            return True
        if (self._root_info is None or folder.stat().st_dev != self._root_info.st_dev
                or self._add(self._fd, os.fsencode(folder), _MASK) < 0):
            return False
        self._parents.add(folder)
        return True

    def covers(self, path: Path) -> bool:
        """从根向下安装。只处理无回退段的路径，随后还要做 Storage 规范核对。"""
        if path == self.root or not path.is_relative_to(self.root):
            return False
        relative = path.relative_to(self.root)
        if ".." in relative.parts:
            return False
        folder = self.root
        try:
            for part in relative.parts[:-1]:
                folder = folder / part
                if not self._watch(folder):
                    return False
        except OSError:
            return False
        return True

    def unchanged(self) -> bool:
        """任何事件（包括队列溢出、卸载和监听失效）均放弃整批快照。"""
        if self._fd < 0 or self._root_info is None:
            return False
        try:
            os.read(self._fd, 4096)
        except BlockingIOError:
            # 祖先目录换版时，旧目录仍能存在，原监听器收不到新根上的事件。
            try:
                if os.path.samestat(self._root_info, self.root.lstat()):
                    return True
            except OSError:
                pass
        except OSError:
            pass
        self.close()
        return False

    def close(self) -> None:
        if self._fd >= 0:
            fd, self._fd = self._fd, -1
            os.close(fd)
