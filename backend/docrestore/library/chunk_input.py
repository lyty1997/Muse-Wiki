# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""固定修订的分块输入。只取已录入的阅读稿、阅读坐标和正文附件身份。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass

from .candidate import Format, Unit
from .contracts import LibraryError, Principal
from .objects import Holder
from .schema import connect
from .sources import _anchors, _version, missing
from .spans import Anchor, Block
from .store import Store


@dataclass(frozen=True)
class Document:
    id: str
    name: str
    format: Format
    blocks: tuple[tuple[str, Block], ...]
    attachments: dict[str, str]
    missing: frozenset[str]


def invalid() -> LibraryError:
    return LibraryError("LIBRARY_STORAGE_INVALID", 503)


def require_current(
    store: Store, db: sqlite3.Connection, principal: Principal,
    source: str, revision: str,
) -> Format:
    principal.require(store.id, write=True)
    store.journal.guard(db)
    row, meta = _version(db, principal, source, revision)
    if row["current_revision_id"] != revision or meta.decision.isolated:
        raise missing()
    return meta.format


def _blocks(
    db: sqlite3.Connection, revision: str,
) -> dict[str, list[tuple[str, Block]]]:
    result: dict[str, list[tuple[str, Block]]] = {}
    cursor = db.execute(
        "SELECT * FROM blocks WHERE revision=? ORDER BY position", (revision,),
    )
    position = 0
    while rows := cursor.fetchmany(256):
        anchors = _anchors(db, revision, rows)
        for row in rows:
            group = result.setdefault(row["unit"], [])
            parts = [Anchor.model_validate_json(a["payload"])
                     for a in anchors[row["id"]]]
            block = Block.model_validate({
                **json.loads(row["payload"]), "anchors": parts,
            })
            if (
                row["position"] != position or block.ordinal != len(group)
                or any(i < 0 or i >= len(group) or group[i][1].kind != "heading"
                       for i in block.headings)
                or (group and group[-1][1].span.end > block.span.start)
                or block.parent != (block.headings[-1] if block.headings else None)
                or row["parent"] != (
                    group[block.parent][0] if block.parent is not None else None
                )
            ):
                raise invalid()
            group.append((row["id"], block))
            position += 1
    return result


def documents(
    store: Store, principal: Principal, source: str, revision: str,
) -> Iterator[tuple[Document, bytes]]:
    """按修订批量校验 DB 关系。解锁再读正文并解析，不长期占写锁。"""
    with store.lock, connect(store.path) as db:
        fmt = require_current(store, db, principal, source, revision)
        blocks = _blocks(db, revision)
        available = {tuple(row) for row in db.execute(
            """SELECT a.unit,a.ref,a.role,a.digest,o.size FROM artifacts a
            JOIN refs r ON a.ref=r.id AND r.digest=a.digest AND r.role=a.role
                AND r.holder=a.revision AND r.scope='revision'
            JOIN objects o ON o.digest=r.digest AND o.state='ready'
            WHERE a.revision=? AND a.role IN ('body','attachment')
                AND (r.expires IS NULL OR r.expires>?)""", (revision, store.clock()),
        )}
        docs: list[Document] = []
        bodies = []
        for row in db.execute(
            """SELECT id,ordinal,payload,reading_version FROM units
            WHERE revision=? ORDER BY ordinal""", (revision,),
        ):
            uid = row["id"]
            unit = Unit.model_validate_json(row["payload"])
            body = unit.body
            if (row["ordinal"] != len(docs) or row["reading_version"] != 1
                    or uid not in blocks or
                    (uid, body.id, body.role, body.sha256, body.size) not in available):
                raise invalid()
            images = {}
            for asset in unit.assets:
                ref = asset.ref
                if ref.role != "attachment":
                    continue
                if (asset.name in images or not asset.retainable or
                        (uid, ref.id, ref.role, ref.sha256, ref.size) not in available):
                    raise invalid()
                images[asset.name] = ref.id
            bodies.append(body)
            docs.append(Document(
                uid, unit.name, fmt, tuple(blocks.pop(uid)), images,
                frozenset(unit.missing),
            ))
        if blocks or not docs:
            raise invalid()
    data = store.objects.read_many(Holder("revision", revision), bodies)
    yield from zip(docs, data, strict=True)
