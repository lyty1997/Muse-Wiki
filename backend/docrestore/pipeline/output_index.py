# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""批内归属查找。索引只排除确实不相交的规范路径，交叠仍由任务管理器判定。"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterator
from pathlib import Path

from docrestore.persistence.database import OutputOwner, OutputVersion, TaskRow
from docrestore.storage.output_watch import OutputWatch


def _ancestors(prefix: str) -> Iterator[str]:
    while prefix.count("/") > 1:
        prefix = prefix.rsplit("/", 1)[0]
        yield prefix


class OutputIndex:
    def __init__(
        self, watch: OutputWatch, revision: int, version: OutputVersion | None,
        in_memory: int,
    ) -> None:
        self.watch = watch
        self.revision = revision
        self.version = version
        self.in_memory = in_memory
        self._owners: dict[str, OutputOwner] = {}
        self.pending: dict[str, TaskRow | None] = {}
        self._dynamic: set[str] = set()
        self._exact: dict[str, set[str]] = defaultdict(set)
        self._below: dict[str, set[str]] = defaultdict(set)

    def build(
        self, owners: dict[str, OutputOwner],
        resolve: Callable[[str, str | None], str | None],
    ) -> bool:
        """先观察目录，再核对落点。别名和旧任务每次都要检查其路径依赖。"""
        if not self.watch.open():
            return False
        self._owners = owners
        for key, owner in owners.items():
            if not owner.claimed:
                continue
            root = owner.output_root
            if (
                root is None or owner.output_dir != root
                or owner.legacy_roots is not None
                or not self.watch.covers(Path(root))
                or (prefix := resolve(root, root)) is None
            ):
                self._dynamic.add(key)
                continue
            self._exact[prefix].add(key)
            for parent in _ancestors(prefix):
                self._below[parent].add(key)
        return self.watch.unchanged()

    def peers(self, task_id: str, prefix: str) -> dict[str, OutputOwner]:
        """只取同目录、子树、祖先及不能索引的持有人。"""
        keys = self._dynamic.copy()
        keys.update(self._exact.get(prefix, ()))
        keys.update(self._below.get(prefix, ()))
        for parent in _ancestors(prefix):
            keys.update(self._exact.get(parent, ()))
        keys.discard(task_id)
        return {k: self._owners[k] for k in keys}

    def contains(self, owner: OutputOwner) -> bool:
        return self._owners.get(owner.task_id) == owner

    def take_row(self, task_id: str) -> TaskRow | None:
        """仅供当前逐项删除。旧任务沿用取持有人时读取的实际分册根。"""
        row = self.pending.pop(task_id, None)
        owner = self._owners.get(task_id)
        if row is None or owner is None:
            return None
        row.legacy_roots = owner.legacy_roots
        return row

    def committed(self, task_id: str, prefix: str, *, loaded: bool) -> None:
        """只扣除当前成功提交的删除，其他并发变更仍会让版本不一致。"""
        self.revision += 1
        if loaded:
            self.in_memory -= 1
        self._owners.pop(task_id, None)
        self._dynamic.discard(task_id)
        self._exact[prefix].discard(task_id)
        for parent in _ancestors(prefix):
            self._below[parent].discard(task_id)
