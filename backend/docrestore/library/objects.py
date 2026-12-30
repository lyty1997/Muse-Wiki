# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""流式写入、无覆盖发布、按独立引用回收资料库对象。"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import re
import shutil
import sqlite3
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Literal

from pydantic import Field

from docrestore.runtime._atomic import rename_noreplace

from .contracts import Contract, LibraryError, digest, new_id
from .files import private_dir, read_file, regular, sync_dir
from .schema import connect

if TYPE_CHECKING:
    from .store import Store

Role = Literal["body", "original", "attachment", "comparison", "preview"]
Scope = Literal["upload", "operation", "stage", "revision", "backup"]
LEASE_SECONDS = 3600
MAX_OBJECT = 200 * 1024 * 1024
_REMOVAL_BATCH = 128
_WRITE_BATCH = 16
_BATCH_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True)
class Holder:
    scope: Scope
    id: str


@dataclass(frozen=True)
class _Upload:
    role: Role
    stream: BinaryIO
    expected: int
    checksum: str | None = None


class Ref(Contract):
    id: str = Field(pattern="^[0-9a-f]{32}$")
    sha256: str = Field(pattern="^[0-9a-f]{64}$")
    size: int = Field(ge=0, le=MAX_OBJECT)
    role: Role


def transfer(
    db: sqlite3.Connection, ref: Ref, source: Holder, target: Holder,
    *, expires: float | None = None,
) -> None:
    """只能转交本持有人当前已有的确切引用，不按摘要复制权限。"""
    changed = db.execute(
        """UPDATE refs SET scope=?,holder=?,expires=?
        WHERE id=? AND digest=? AND role=? AND scope=? AND holder=?""",
        (target.scope, target.id, expires, ref.id, ref.sha256, ref.role,
         source.scope, source.id),
    )
    if changed.rowcount != 1:
        raise LibraryError("SNAPSHOT_CHANGED")


def drop_refs(db: sqlite3.Connection, holder: Holder) -> None:
    db.execute("DELETE FROM refs WHERE scope=? AND holder=?", (holder.scope, holder.id))


def _stream(stream: BinaryIO, tmp: Path, expected: int) -> str:
    checksum = hashlib.sha256()
    count = 0
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as out:
        while chunk := stream.read(min(1024 * 1024, expected + 1 - count)):
            count += len(chunk)
            if count > expected:
                raise LibraryError("OBJECT_SIZE_MISMATCH", 422)
            checksum.update(chunk)
            out.write(chunk)
        if count != expected:
            raise LibraryError("OBJECT_SIZE_MISMATCH", 422)
        out.flush()
        os.fsync(out.fileno())
    return checksum.hexdigest()


def _identity(path: Path) -> str:
    info = regular(path)
    return f"{info.st_dev}:{info.st_ino}"


def _lease_batches(
    rows: Iterable[sqlite3.Row], writing: set[str],
) -> Iterator[list[str]]:
    """限制每次写锁内核对的租约数和文件总量。尚未退出的写者不参与。"""
    batch: list[str] = []
    size = 0
    for token, expected in rows:
        if token in writing:
            continue
        # 损坏的预留单独交给写事务核实，不能阻塞本轮其他租约。
        if not isinstance(expected, int) or not 0 <= expected <= MAX_OBJECT:
            expected = _BATCH_BYTES + 1
        if batch and (len(batch) == _REMOVAL_BATCH or size + expected > _BATCH_BYTES):
            yield batch
            batch = []
            size = 0
        batch.append(token)
        size += expected
    if batch:
        yield batch


class RemovalDeferred(LibraryError):
    """清理中的无主对象暂时无法移除，不影响身份核对和其他引用。"""


class Objects:
    def __init__(self, store: Store) -> None:
        self.store = store
        self.root = store.settings.library_root / "objects"
        self.incoming = self.root.parent / "incoming"
        self._writing: set[str] = set()

    def bind_generation(self) -> None:
        """切换主库时由同一文件选中对象代次，原目录不重新开放。"""
        with connect(self.store.path) as db:
            row = db.execute("SELECT token FROM storage_generation").fetchone()
        if row:
            if not re.fullmatch("[0-9a-f]{32}", row[0]):
                raise LibraryError("LIBRARY_STORAGE_INVALID", 503)
            folder = self.store.settings.library_root / "restored" / row[0]
            if folder.resolve() != folder or not folder.is_dir():
                raise LibraryError("LIBRARY_STORAGE_INVALID", 503)
            self.root = folder / "objects"
            self.incoming = folder / "incoming"

    def object_path(self, sha256: str) -> Path:
        if not re.fullmatch("[0-9a-f]{64}", sha256) or self.root.is_symlink():
            raise LibraryError("LIBRARY_STORAGE_INVALID", 503)
        return self.root / sha256

    def _reserve(self, batch: list[_Upload]) -> list[str]:
        """只预留放得下的连续前缀。已交付的重复材料可能在前一次提交后释放预留。"""
        if any(not 0 <= item.expected <= MAX_OBJECT for item in batch):
            raise LibraryError("LIBRARY_FILE_TOO_LARGE", 413)
        tokens = []
        with connect(self.store.path, write=True) as db:
            quota = self.store.settings.quota_bytes
            reserved = self._reserved(db)
            capacity = shutil.disk_usage(self.root).free
            if quota is not None:
                capacity = min(capacity, quota - self._occupied(db))
            expires = self.store.clock() + LEASE_SECONDS
            for item in batch:
                reserved += item.expected
                if reserved > capacity:
                    break
                token = new_id()
                db.execute(
                    "INSERT INTO leases(token,expected,expires) VALUES(?,?,?)",
                    (token, item.expected, expires),
                )
                tokens.append(token)
            if not tokens:
                raise LibraryError("LIBRARY_QUOTA_EXCEEDED", 507)
        return tokens

    def put(self, holder: Holder, role: Role, data: bytes) -> Ref:
        return self.publish(holder, role, io.BytesIO(data), len(data))

    def put_many(
        self, holder: Holder, items: Iterable[tuple[Role, bytes]],
    ) -> list[Ref]:
        """全部成功才交付引用，后续取件或发布失败只撤回本次已提交的部分。"""
        batch: list[_Upload] = []
        owned: list[Ref] = []

        def flush() -> None:
            while batch:
                refs = self._publish(holder, batch)
                owned.extend(refs)
                del batch[:len(refs)]

        size = 0
        try:
            for role, data in items:
                if batch and size + len(data) > _BATCH_BYTES:
                    flush()
                    size = 0
                batch.append(_Upload(role, io.BytesIO(data), len(data)))
                size += len(data)
                del data  # 已由本批流持有。独占一批的大文件不能留到下一次取件。
                if len(batch) == _WRITE_BATCH or size >= _BATCH_BYTES:
                    flush()
                    size = 0
            flush()
            return owned
        except Exception:
            if owned:
                self.release(holder, owned)
            raise

    def publish(
        self, holder: Holder, role: Role, stream: BinaryIO, expected: int,
        *, checksum: str | None = None,
    ) -> Ref:
        """独立预留允许并发传输，串行窗口仅覆盖最终发布和登记。"""
        return self._publish(holder, [_Upload(role, stream, expected, checksum)])[0]

    def _publish(self, holder: Holder, batch: list[_Upload]) -> list[Ref]:
        if self.incoming.is_symlink():
            raise LibraryError("LIBRARY_STORAGE_INVALID", 503)
        with self.store.lock:
            tokens = self._reserve(batch)
            self._writing.update(tokens)
        try:
            written = self._write_temporary(tokens, batch[:len(tokens)])
            with self.store.lock:
                with connect(self.store.path, write=True) as db:
                    now = self.store.clock()
                    updated = db.executemany(
                        """UPDATE leases SET digest=?,identity=?
                        WHERE token=? AND expires>?""",
                        ((r.sha256, _identity(self.incoming / t), t, now)
                         for t, r in written),
                    )
                    if updated.rowcount != len(tokens):
                        raise LibraryError("LEASE_EXPIRED")
                self._install(written)
                self._register(written, holder)
            return [r for _, r in written]
        except Exception:
            with self.store.lock:
                self._abandon(tokens)
            raise
        finally:
            with self.store.lock:
                self._writing.difference_update(tokens)

    def _write_temporary(
        self, tokens: list[str], batch: list[_Upload],
    ) -> list[tuple[str, Ref]]:
        """单流留在调用线程。多个独立内存流只并行写临时文件，失败也等所有写者退出。"""
        def write(token: str, item: _Upload) -> tuple[str, Ref]:
            actual = _stream(item.stream, self.incoming / token, item.expected)
            if item.checksum is not None and item.checksum != actual:
                raise LibraryError("OBJECT_DIGEST_MISMATCH", 422)
            return token, Ref(
                id=new_id(), sha256=actual, size=item.expected, role=item.role,
            )

        if len(tokens) == 1:
            return [write(tokens[0], batch[0])]
        with ThreadPoolExecutor(max_workers=4) as pool:
            return list(pool.map(write, tokens, batch))

    def _install(self, written: list[tuple[str, Ref]]) -> None:
        """同批新文件还没有 objects 行，只有本批已核实的摘要才可直接复用。"""
        installed: set[str] = set()
        existing: set[str] = set()
        for token, ref in written:
            temp = self.incoming / token
            target = self.object_path(ref.sha256)
            try:
                rename_noreplace(temp, target)
            except FileExistsError:
                if digest(read_file(target, ref.size)) != ref.sha256:
                    raise LibraryError("OBJECT_DIGEST_MISMATCH", 503) from None
                if ref.sha256 not in installed:
                    existing.add(ref.sha256)
                temp.unlink()
            installed.add(ref.sha256)
        if existing:
            marks = ",".join("?" for _ in existing)
            with connect(self.store.path) as db:
                ready = db.execute(
                    f"""SELECT count(*) FROM objects WHERE state='ready'
                    AND digest IN ({marks})""", tuple(existing),  # noqa: S608
                ).fetchone()[0]
            if ready != len(existing):
                raise LibraryError("OBJECT_NOT_AVAILABLE", 503)
        sync_dir(self.root)
        sync_dir(self.incoming)

    def _register(self, written: list[tuple[str, Ref]], holder: Holder) -> None:
        expires = None
        with connect(self.store.path, write=True) as db:
            now = self.store.clock()
            if holder.scope in ("operation", "upload"):
                expires = now + LEASE_SECONDS
            consumed = db.executemany(
                "DELETE FROM leases WHERE token=? AND digest=? AND expires>?",
                ((t, r.sha256, now) for t, r in written),
            )
            if consumed.rowcount != len(written):
                raise LibraryError("LEASE_EXPIRED")
            db.executemany(
                """INSERT INTO objects VALUES(?,?,'ready')
                ON CONFLICT(digest) DO NOTHING""",
                ((r.sha256, r.size) for _, r in written),
            )
            inserted = db.executemany(
                """INSERT INTO refs SELECT ?,digest,?,?,?,? FROM objects
                WHERE digest=? AND size=? AND state='ready'""",
                ((r.id, holder.scope, holder.id, r.role, expires, r.sha256, r.size)
                 for _, r in written),
            )
            if inserted.rowcount != len(written):
                raise LibraryError("OBJECT_COLLECTING")

    def read(self, holder: Holder, ref: Ref) -> bytes:
        with self.store.lock, connect(self.store.path) as db:
            return next(self._read_batch(db, holder, [ref]))

    def verify(self, ref: Ref) -> bytes:
        data = read_file(self.object_path(ref.sha256), ref.size)
        if len(data) != ref.size or digest(data) != ref.sha256:
            raise LibraryError("OBJECT_DIGEST_MISMATCH", 503)
        return data

    def _read_batch(
        self, db: sqlite3.Connection, holder: Holder, refs: list[Ref],
    ) -> Iterator[bytes]:
        """由调用者持有实例锁。只复用本批授权查询，每份文件仍核对摘要和长度。"""
        marks = ",".join("?" for _ in refs)
        rows = {row["id"]: row for row in db.execute(
            f"""SELECT f.id,f.digest,f.role,o.size,f.expires
            FROM refs f JOIN objects o ON o.digest=f.digest
            WHERE f.id IN ({marks}) AND f.scope=? AND f.holder=? AND o.state='ready'""",  # noqa: S608
            (*(ref.id for ref in refs), holder.scope, holder.id),
        )}
        for ref in refs:
            row = rows.get(ref.id)
            if (
                row is None or row["digest"] != ref.sha256 or row["role"] != ref.role
                or row["size"] != ref.size
                or (row["expires"] is not None and row["expires"] <= self.store.clock())
            ):
                raise LibraryError("LIBRARY_NOT_FOUND", 404)
            yield self.verify(ref)

    def verify_refs(
        self, db: sqlite3.Connection, holder: Holder, refs: list[Ref],
    ) -> None:
        """在暂存转交前的受保护事务中逐份校验，不累计正文。"""
        for start in range(0, len(refs), 256):
            for checked in self._read_batch(db, holder, refs[start:start + 256]):
                del checked  # 纯校验，下一次完整读取前释放文件。

    def read_many(self, holder: Holder, refs: list[Ref]) -> Iterator[bytes]:
        """解锁后才交给解析器。每批至多 256 份、4 MiB，单个更大的文件独占一批。"""
        start = 0
        while start < len(refs):
            stop = start + 1
            size = refs[start].size
            while stop < min(start + 256, len(refs)):
                size += refs[stop].size
                if size > _BATCH_BYTES:
                    break
                stop += 1
            with self.store.lock, connect(self.store.path) as db:
                data = list(self._read_batch(db, holder, refs[start:stop]))
            yield from data
            del data
            start = stop

    def release(self, holder: Holder, refs: list[Ref] | None = None) -> None:
        with self.store.lock:
            with connect(self.store.path, write=True) as db:
                if refs is None:
                    drop_refs(db, holder)
                else:
                    db.executemany(
                        "DELETE FROM refs WHERE scope=? AND holder=? AND id=?",
                        [(holder.scope, holder.id, ref.id) for ref in refs],
                    )
            self.collect()

    @staticmethod
    def _unlink_unpublished(path: Path, lease: sqlite3.Row) -> None:
        if not path.exists():
            return
        if lease["digest"] and (
            _identity(path) != lease["identity"]
            or regular(path).st_size != lease["expected"]
            or digest(read_file(path, MAX_OBJECT)) != lease["digest"]
        ):
            logging.getLogger(__name__).warning("待回收文件已换版，保留供对账")
            return
        path.unlink()

    def _discard_lease(self, row: sqlite3.Row) -> None:
        """临时件按租约核实，已发布的同摘要对象不能跟随临时件删除。"""
        token, size, key = row["token"], row["expected"], row["digest"]
        if (
            not isinstance(token, str) or not re.fullmatch("[0-9a-f]{32}", token)
            or not isinstance(size, int) or not 0 <= size <= MAX_OBJECT
            or (key is not None and (
                not isinstance(key, str) or not re.fullmatch("[0-9a-f]{64}", key)
            ))
        ):
            raise LibraryError("LIBRARY_STORAGE_INVALID", 503)
        self._unlink_unpublished(self.incoming / token, row)
        if key is not None and row["unregistered"]:
            self._unlink_unpublished(self.object_path(key), row)

    def _abandon(self, tokens: list[str], *, deadline: float | None = None) -> None:
        """按批在写事务内重查登记和期限。只提交成功项，失败项仍保留租约。"""
        if self.incoming.is_symlink():
            raise LibraryError("LIBRARY_STORAGE_INVALID", 503)
        first: OSError | LibraryError | None = None
        marks = ",".join("?" for _ in tokens)
        with connect(self.store.path, write=True) as db:
            rows = db.execute(
                f"""SELECT l.token,l.digest,l.identity,l.expected,
                    l.digest IS NOT NULL AND o.digest IS NULL AS unregistered
                    FROM leases l LEFT JOIN objects o ON o.digest=l.digest
                    WHERE l.token IN ({marks})
                    AND (? IS NULL OR l.expires<=?)""",  # noqa: S608
                (*tokens, deadline, deadline),
            ).fetchall()
            done = []
            installed = False
            for row in rows:
                try:
                    self._discard_lease(row)
                except (OSError, LibraryError) as error:
                    if first is None:
                        first = error
                else:
                    done.append(row["token"])
                    installed |= bool(row["unregistered"])
            if done:
                # 某次中断可能发生在删除文件与同步目录之间。文件缺失也要同步。
                sync_dir(self.incoming)
                if installed:
                    sync_dir(self.root)
                placeholders = ",".join("?" for _ in done)
                db.execute(f"DELETE FROM leases WHERE token IN ({placeholders})", done)  # noqa: S608
        if first is not None:
            raise first

    def _reclaim_leases(self, *, deadline: float | None = None) -> None:
        """仅启动恢复能处理上次进程遗留的未过期租约。"""
        query = "SELECT token,expected FROM leases"
        with connect(self.store.path) as db:
            if deadline is None:
                rows = db.execute(query).fetchall()
            else:
                rows = db.execute(query + " WHERE expires<=?", (deadline,)).fetchall()
        first: OSError | LibraryError | None = None
        for batch in _lease_batches(rows, self._writing):
            try:
                self._abandon(batch, deadline=deadline)
            except (OSError, LibraryError) as error:
                if first is None:
                    first = error
        if first is not None:
            raise first

    def recover(self) -> None:
        """实例独占锁保证前一进程已无在途写入。"""
        with connect(self.store.path) as db:
            if not self.root.exists() and db.execute(
                "SELECT 1 FROM objects WHERE state='ready' LIMIT 1"
            ).fetchone():
                raise LibraryError("LIBRARY_STORAGE_INVALID", 503)
        private_dir(self.root)
        private_dir(self.incoming)
        self._reclaim_leases()
        try:
            self.collect()
        except RemovalDeferred:
            logging.getLogger(__name__).warning("仍有无主文件待清理，服务启动后重试")

    def collect(self, *, stage: str | None = None) -> None:
        """录入后只核对撤回清单。全量扫描另处理过期租约和未同步的删除。"""
        with self.store.lock:
            first: OSError | LibraryError | None = None
            if stage is None:
                try:
                    self._reclaim_leases(deadline=self.store.clock())
                except (OSError, LibraryError) as error:
                    first = error
            with connect(self.store.path, write=True) as db:
                pending = self._claim(db, stage)
            for start in range(0, len(pending), _REMOVAL_BATCH):
                try:
                    self._remove_batch(pending[start:start + _REMOVAL_BATCH])
                except (OSError, LibraryError) as error:
                    if first is None:
                        first = error
            if first is not None:
                code = (
                    first.code if isinstance(first, LibraryError) else "CLEANUP_FAILED"
                )
                raise RemovalDeferred(code, 503) from first

    def _claim(self, db: sqlite3.Connection, stage: str | None) -> list[sqlite3.Row]:
        """先提交无主认领，再操作文件。候选只取摘要，便于按索引顺序核对引用。"""
        if stage is None:
            now = self.store.clock()
            db.execute("DELETE FROM uploads WHERE expires<=?", (now,))
            db.execute("DELETE FROM refs WHERE expires<=?", (now,))
            candidates = "SELECT c.digest FROM objects c WHERE"
            scope = ""
        else:
            candidates = "SELECT c.digest FROM stage_cleanup c WHERE c.stage=? AND"
            scope = "AND digest IN (SELECT digest FROM stage_cleanup WHERE stage=?)"
        args = () if stage is None else (stage,)
        # refs.digest 必填，leases.digest 在流式写入期间可以为空。
        db.execute(
            f"""UPDATE objects SET state='collecting' WHERE digest IN (
               {candidates} c.digest NOT IN (SELECT digest FROM refs)
               AND NOT EXISTS (SELECT 1 FROM leases WHERE leases.digest=c.digest)
            )""", args,  # noqa: S608
        )
        pending: list[sqlite3.Row] = db.execute(
            f"""SELECT digest FROM objects WHERE state='collecting' {scope}
            AND NOT EXISTS (SELECT 1 FROM leases WHERE leases.digest=objects.digest)
            AND NOT EXISTS (SELECT 1 FROM refs WHERE refs.digest=objects.digest)""",  # noqa: S608
            args,
        ).fetchall()
        return pending

    def _remove_batch(self, pending: list[sqlite3.Row]) -> None:
        """先清理能核实的文件并提交成功项，再报告首个失败。"""
        first: OSError | LibraryError | None = None
        removed: list[str] = []
        for (key,) in pending:
            try:
                self._remove(key)
                removed.append(key)
            except (OSError, LibraryError) as error:
                if first is None:
                    first = error
        if removed:
            self._confirm_removed(removed)
        if first is not None:
            raise first

    def _remove(self, sha256: str) -> None:
        """只操作已认领的文件。登记必须等本批目录同步成功后才可删除。"""
        path = self.object_path(sha256)
        if path.exists() or path.is_symlink():
            if digest(read_file(path, MAX_OBJECT)) != sha256:
                raise LibraryError("OBJECT_DIGEST_MISMATCH", 503)
            path.unlink()

    def _confirm_removed(self, removed: list[str]) -> None:
        """目录相同且仍持有实例锁。重启后文件已不在也必须先同步目录。"""
        sync_dir(self.root)
        absent = []
        for key in removed:
            try:
                self.object_path(key).lstat()
            except FileNotFoundError:
                absent.append((key,))
        with connect(self.store.path, write=True) as db:
            deleted = db.executemany(
                """DELETE FROM objects WHERE digest=? AND state='collecting'
                AND NOT EXISTS (SELECT 1 FROM leases WHERE leases.digest=objects.digest)
                AND NOT EXISTS (SELECT 1 FROM refs WHERE refs.digest=objects.digest)""",
                absent,
            )
        if deleted.rowcount != len(removed):
            # 其余核实成功的项目已提交。新占用或重新出现的文件留待下次对账。
            raise RemovalDeferred("CLEANUP_FAILED", 503)

    @staticmethod
    def _occupied(db: sqlite3.Connection) -> int:
        return int(db.execute(
            "SELECT coalesce(sum(size),0) FROM objects"
        ).fetchone()[0])

    @staticmethod
    def _reserved(db: sqlite3.Connection) -> int:
        return int(db.execute(
            "SELECT coalesce(sum(expected),0) FROM leases"
        ).fetchone()[0])

    def usage(self) -> dict[str, int]:
        """对账只输出计数，不显示路径和内容标识。"""
        with self.store.lock, connect(self.store.path) as db:
            occupied, reserved = self._occupied(db), self._reserved(db)
            actual = sum(
                regular(item).st_size for root in (self.root, self.incoming)
                for item in root.iterdir()
            )
            return {
                "registered": occupied, "reserved": reserved, "actual": actual,
                "extra": max(0, actual - occupied),
                "refs": db.execute("SELECT count(*) FROM refs").fetchone()[0],
                "leases": db.execute("SELECT count(*) FROM leases").fetchone()[0],
                "collecting": db.execute(
                    "SELECT count(*) FROM objects WHERE state='collecting'"
                ).fetchone()[0],
            }
