# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""正式库白名单。只从同一个读视图取行，在新文件中重建所有约束。"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import ExitStack, closing
from itertools import groupby
from pathlib import Path
from typing import Literal, TypeAlias

from pydantic import Field

from .candidate import Unit
from .contracts import Contract, LibraryError, canonical, digest
from .files import read_file, regular
from .journal import Id, advance, checkpoint
from .objects import MAX_OBJECT
from .schema import VERSION, check_integrity, tables_at
from .selection import Hash, Metadata, revision_facets
from .spans import Anchor, Block, Lines, Reading
from .store import Head

# 表名与筛选条件只来自这里。新增表默认不能进入备份。
_COPY = {
    "collections": "owner='owner'",
    "sources": "id IN (SELECT id FROM kept_sources)",
    "revisions": "id IN (SELECT id FROM kept_revisions)",
    "memberships": "source IN (SELECT id FROM kept_sources)",
    "units": "revision IN (SELECT id FROM kept_revisions)",
    "blocks": "revision IN (SELECT id FROM kept_revisions)",
    "anchors": "revision IN (SELECT id FROM kept_revisions)",
    "artifacts": "revision IN (SELECT id FROM kept_revisions)",
    "refs": "scope='revision' AND holder IN (SELECT id FROM kept_revisions)",
    "objects": """digest IN (
        SELECT digest FROM refs WHERE scope='revision'
        AND holder IN (SELECT id FROM kept_revisions))""",
    "receipts": "operation='admit' AND owner='owner'",
    "restrictions": "1",
    "erasures": "1",
}


def invalid() -> LibraryError:
    return LibraryError("BACKUP_INVALID", 503)


class File(Contract):
    sha256: Hash
    size: int = Field(ge=0)


def inspect_file(
    source: Path, expected: File | None = None, target: Path | None = None,
) -> File:
    """可同时复制和核对。目录由本次操作独占，目标必须是新文件。"""
    stat = regular(source)
    if expected and stat.st_size != expected.size:
        raise invalid()
    checksum = hashlib.sha256()
    with ExitStack() as stack:
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        stream = stack.enter_context(os.fdopen(fd, "rb"))
        if not os.path.samestat(stat, os.fstat(fd)):
            raise invalid()
        out = None
        if target is not None:
            output = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            out = stack.enter_context(os.fdopen(output, "wb"))
        size = 0
        while chunk := stream.read(1024 * 1024):
            size += len(chunk)
            if size > stat.st_size:
                raise invalid()
            checksum.update(chunk)
            if out is not None:
                out.write(chunk)
        result = File(sha256=checksum.hexdigest(), size=size)
        after = regular(source)
        if (
            size != stat.st_size or (expected and expected != result)
            or not os.path.samestat(stat, after)
            or stat.st_ctime_ns != after.st_ctime_ns
        ):
            raise invalid()
        if out is not None:
            out.flush()
            os.fsync(out.fileno())
    return result


class Manifest(Contract):
    format_version: Literal[1] = 1
    schema_version: int
    backup_id: Id
    checkpoint: Head
    database: File
    objects: list[File]
    counts: dict[str, int]


class Receipt(Contract):
    state: Literal["admitted"]
    operation_id: Id
    source_id: Id
    revision_id: Id
    reused: bool


def complete_erasures(source: sqlite3.Connection, target: sqlite3.Connection) -> None:
    """正式副本只保留有效修订的对象。按最终清单结算尚未核对的共享份数。"""
    # 停读后、撤销引用前仍能从修订取到摘要。撤销后只剩待查项，已计入的不得重算。
    # 只把计数写入副本，不把已撤销的文件摘要带入备份。
    with closing(source.execute(
        """SELECT source,digest FROM pending_objects
        UNION
        SELECT s.source,f.digest FROM restrictions s
        CROSS JOIN revisions r ON r.source=s.source
        CROSS JOIN refs f ON f.scope='revision' AND f.holder=r.id
        WHERE s.state='stopped'"""
    )) as pending:
        target.executemany(
            """UPDATE erasures SET shared=shared+1
            WHERE source=? AND EXISTS (SELECT 1 FROM objects WHERE digest=?)""",
            pending,
        )
    target.execute("DELETE FROM pending_objects")
    target.execute("UPDATE restrictions SET state='deleted',error=NULL")


def copy_formal(
    source: sqlite3.Connection, target: sqlite3.Connection, head: Head,
) -> None:
    source.execute(
        """CREATE TEMP VIEW kept_sources AS SELECT id FROM sources s
        WHERE owner='owner' AND NOT EXISTS (
            SELECT 1 FROM restrictions WHERE source=s.id)"""
    )
    source.execute(
        """CREATE TEMP VIEW kept_revisions AS SELECT id FROM revisions
        WHERE source IN (SELECT id FROM kept_sources)"""
    )
    advance(target, head)
    visibility = source.execute("SELECT visibility FROM library").fetchone()[0]
    target.execute("UPDATE library SET visibility=?", (visibility,))
    target.execute("PRAGMA defer_foreign_keys=ON")
    for table, predicate in _COPY.items():
        with closing(source.execute(
            f"SELECT * FROM {table} WHERE {predicate} ORDER BY rowid"  # noqa: S608
        )) as rows:
            columns = ",".join("?" for _ in rows.description)
            target.executemany(
                f"INSERT INTO {table} VALUES({columns})", rows,  # noqa: S608
            )
    complete_erasures(source, target)
    check_integrity(target)


def inventory(db: sqlite3.Connection) -> list[File]:
    with closing(db.execute("SELECT digest,size FROM objects ORDER BY digest")) as rows:
        return [File(sha256=row[0], size=row[1]) for row in rows]


_Groups: TypeAlias = Iterator[tuple[str, Iterator[sqlite3.Row]]]


def _take(groups: _Groups, expected: str) -> Iterator[sqlite3.Row]:
    """严格逐组消费。缺行或组错位时不能把下一单元的记录当成当前记录。"""
    group = next(groups, None)
    if group is None or group[0] != expected:
        raise invalid()
    return group[1]


def _block_tree(
    rows: Iterator[sqlite3.Row], evidence: _Groups, lines: Lines, position: int,
) -> list[Block]:
    blocks: list[Block] = []
    ids: list[str] = []
    for i, row in enumerate(rows):
        anchors = []
        for j, anchor in enumerate(_take(evidence, row["id"])):
            if j != anchor["ordinal"]:
                raise invalid()
            anchors.append(Anchor.model_validate_json(anchor["payload"]))
        block = Block.model_validate({**json.loads(row["payload"]), "anchors": anchors})
        if (
            row["position"] != position + i or block.ordinal != i or not anchors
            or (block.parent is not None and not 0 <= block.parent < i)
            or row["parent"] != (
                ids[block.parent] if block.parent is not None else None
            )
        ):
            raise invalid()
        for span in (block.span, *(a.span for a in anchors)):
            if lines.span(span.start, span.end) != span:
                raise invalid()
            lines.read(span)
        blocks.append(block)
        ids.append(row["id"])
    if not blocks:
        raise invalid()
    return blocks


def _unit(
    root: Path, row: sqlite3.Row, position: int, materials: _Groups,
    blocks: _Groups, evidence: _Groups,
) -> Unit:
    unit = Unit.model_validate_json(row["payload"])
    uid = row["id"]
    expected = {(r.id, r.role, r.sha256, r.size)
                for r in (unit.body, *(a.ref for a in unit.assets))}
    actual = {r[1:] for r in _take(materials, uid)}
    if actual != expected or len(actual) != len(unit.assets) + 1:
        raise invalid()
    body = read_file(root / unit.body.sha256, MAX_OBJECT)
    if len(body) != unit.body.size or digest(body) != unit.body.sha256:
        raise invalid()
    lines = Lines(body)
    if json.loads(row["line_starts"]) != lines.starts:
        raise invalid()
    reading = Reading(
        version=row["reading_version"], body_sha256=unit.body.sha256,
        line_starts=lines.starts,
        blocks=_block_tree(_take(blocks, uid), evidence, lines, position),
    )
    return unit.model_copy(update={"reading": reading})


def _check_revision(
    root: Path, row: sqlite3.Row, records: Iterator[sqlite3.Row],
    materials: _Groups, blocks: _Groups, evidence: _Groups,
) -> int:
    count = 0

    def checked_units() -> Iterator[Unit]:
        nonlocal count
        position = 0
        for i, data in enumerate(records):
            if i != data["ordinal"]:
                raise invalid()
            unit = _unit(root, data, position, materials, blocks, evidence)
            if not unit.reading:
                raise invalid()
            position += len(unit.reading.blocks)
            count += len(unit.assets) + 1
            yield unit

    metadata = Metadata.model_validate_json(row["metadata"])
    facets = revision_facets(metadata, checked_units())
    if (
        not count or metadata.decision.isolated or json.loads(row["facets"]) != facets
        or digest(canonical(facets)) != row["fingerprint"]
    ):
        raise invalid()
    return count


def _check_revisions(db: sqlite3.Connection, root: Path) -> int:
    """一次顺序读完各层。主键在全库唯一，复合外键已由 check_integrity 核对。"""
    # groupby 及异常栈都可能延长底层游标寿命。提前退出时释放所有未读完的语句。
    with ExitStack() as cursors:
        def rows(sql: str) -> sqlite3.Cursor:
            return cursors.enter_context(closing(db.execute(sql)))

        units = groupby(rows(
            "SELECT * FROM units ORDER BY revision,ordinal",
        ), lambda r: r["revision"])
        materials = groupby(rows(
            """SELECT a.unit,a.ref,a.role,a.digest,o.size FROM artifacts a
            JOIN units u ON u.revision=a.revision AND u.id=a.unit
            JOIN refs f ON a.ref=f.id AND a.role=f.role AND a.digest=f.digest
            JOIN objects o ON o.digest=f.digest
            WHERE f.holder=a.revision AND f.scope='revision' AND f.expires IS NULL
            AND o.state='ready' ORDER BY u.revision,u.ordinal""",
        ), lambda r: r["unit"])
        blocks = groupby(rows(
            "SELECT * FROM blocks ORDER BY revision,position",
        ), lambda r: r["unit"])
        # 分开读取，含许多锚点的大表格也只读一次块正文。
        evidence = groupby(rows(
            """SELECT a.block,a.ordinal,a.payload FROM blocks b
            JOIN anchors a ON a.block=b.id ORDER BY b.revision,b.position,a.ordinal""",
        ), lambda r: r["block"])
        count = 0
        for row in rows("SELECT * FROM revisions ORDER BY id"):
            count += _check_revision(
                root, row, _take(units, row["id"]), materials, blocks, evidence,
            )
        if any(next(groups, None) is not None
               for groups in (units, materials, blocks, evidence)):
            raise invalid()
        return count


def _check_objects(db: sqlite3.Connection, root: Path) -> None:
    """正文在重建块时逐项核验，其他角色从落盘副本独立重读。"""
    files = inventory(db)
    if (
        root.resolve() != root or not root.is_dir()
        or sorted(p.name for p in root.iterdir()) != [item.sha256 for item in files]
    ):
        raise invalid()
    bodies = {r[0] for r in db.execute(
        "SELECT DISTINCT digest FROM artifacts WHERE role='body'"
    )}
    for item in files:
        if item.size > MAX_OBJECT:
            raise invalid()
        if item.sha256 not in bodies:
            inspect_file(root / item.sha256, item)


def verify_formal(
    db: sqlite3.Connection, root: Path, head: Head, *, restored: bool = False,
) -> dict[str, int]:
    """核对行、所属关系、全部固定块、读取精度和修订指纹。"""
    if (
        db.execute("PRAGMA user_version").fetchone()[0] != VERSION
        or checkpoint(db, head.store_id) != head
    ):
        raise invalid()
    check_integrity(db)
    allowed = {"library", "checkpoint", *_COPY}
    if restored:
        allowed.add("storage_generation")
    counts = {
        name: db.execute(f"SELECT count(*) FROM {name}").fetchone()[0]  # noqa: S608
        for name in tables_at(VERSION)
    }
    if any(total for name, total in counts.items() if name not in allowed):
        raise invalid()
    if db.execute(
        """SELECT 1 FROM restrictions r LEFT JOIN sources s ON s.id=r.source
        WHERE s.id IS NOT NULL OR r.state<>'deleted'"""
    ).fetchone():
        raise invalid()
    if db.execute(
        """SELECT 1 FROM objects o WHERE NOT EXISTS (
        SELECT 1 FROM refs f WHERE f.digest=o.digest)"""
    ).fetchone():
        raise invalid()
    _check_objects(db, root)
    expected = _check_revisions(db, root)
    if expected != counts["artifacts"] or expected != counts["refs"]:
        raise invalid()
    for row in db.execute("SELECT * FROM receipts"):
        if row["operation"] != "admit" or row["owner"] != "owner":
            raise invalid()
        Receipt.model_validate_json(row["result"])
    return counts
