# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""按当前时间与本人身份投影暂存清单。列表、轮询和下载不共享内容授权。"""

from __future__ import annotations

import io
import sqlite3
from dataclasses import dataclass
from zipfile import ZIP_DEFLATED, ZipFile

from docrestore.output.markdown_refs import reading_markup

from .candidate import Asset, Candidate
from .contracts import LibraryError, Principal, canonical, digest
from .decisions import key_hash, next_page, page_position, record, replay
from .objects import Holder
from .schema import connect
from .staging import Group, active, candidate_for, timing
from .store import Store

_COLUMNS = """
    SELECT o.id AS operation,o.batch,o.ordinal,o.created,o.reason,
           o.state AS status,s.id,s.version,s.name,s.published,s.expires,
           s.state,s.error,s.outcome,
           CASE WHEN o.state IN ('preparing','failed') THEN 'preparing'
                WHEN s.state='discarding' THEN 'cleanup'
                WHEN s.outcome IS NOT NULL OR o.state='dismissed' THEN 'closed'
                WHEN s.expires<=? THEN 'cleanup'
                ELSE s.state END AS bucket
"""
_LIST = _COLUMNS + """
    FROM operations o LEFT JOIN stages s ON o.id=s.op
    WHERE o.owner=?
"""
# 先扫描未关闭或待清理的暂存，再按主键回查操作。普通 JOIN 可能为排序先扫
# operations_owner，导致每个空分组仍需回查全部已结束记录。
_OPEN = _COLUMNS + " FROM stages s CROSS JOIN operations o ON o.id=s.op WHERE o.owner=?"


def _summary(row: sqlite3.Row, principal: Principal, now: float) -> dict[str, object]:
    operation = row["operation"]
    group = row["bucket"]
    if group == "cleanup":
        expired = row["outcome"] is None
        return {
            "operation_id": operation,
            "state": "expired" if expired else "discarding",
            "reason": row["error"] or row["outcome"] or "expired",
            "retryable": True,
        }
    if group == "closed":
        return {"operation_id": operation, "state": row["state"] or "dismissed"}
    item: dict[str, object] = {
        "operation_id": operation, "ordinal": row["ordinal"],
        "batch_id": row["batch"], "state": row["status"],
    }
    if group == "preparing":
        item.update(
            reason=row["reason"],
            retryable=(row["status"] == "failed"
                       and row["reason"] != "READING_LIMIT_EXCEEDED"),
        )
        return item
    item.update(
        stage_id=row["id"], state=group, state_version=row["version"],
        **timing(row, now),
    )
    if group == "isolated":
        item.update(reason="ENTITY_CHECK_INCOMPLETE", can_preview=principal.local)
    else:
        item.update(name=row["name"], can_preview=True)
    return item


def _operation_page(
    db: sqlite3.Connection, owner: str, group: Group, now: float,
    position: tuple[float, str], size: int,
) -> list[sqlite3.Row]:
    """size 包含下一页探测行。所有候选仍须用同一时钟检查实际分组和所有者。"""
    args: tuple[str | float, ...] = ()
    if group == "preparing":
        query = _LIST + " AND (o.state='preparing' OR o.state='failed')"
    else:
        if group == "cleanup":
            match = "s.state='discarding' OR (s.outcome IS NULL AND s.expires<=?)"
            args = (now,)
        else:
            match = "s.state=? AND s.outcome IS NULL AND s.expires>?"
            args = (group, now)
        # 只数到一页。全库无候选可以直接返回，有候选仍要按本人身份过滤。
        amount = db.execute(
            f"SELECT count(*) FROM (SELECT 1 FROM stages s WHERE {match} LIMIT ?)",  # noqa: S608
            (*args, size),
        ).fetchone()[0]
        if not amount:
            return []
        if amount == size:
            # 密集分组沿操作时间倒排，至多探查四页。局部不足一页不能断言已到底。
            recent: list[sqlite3.Row] = db.execute(
                f"""SELECT * FROM ({_LIST} AND (o.created,o.id)<(?,?)
                ORDER BY o.created DESC,o.id DESC LIMIT ?) WHERE bucket=?
                ORDER BY created DESC,operation DESC LIMIT ?""",  # noqa: S608
                (now, owner, *position, 4 * size, group, size),
            ).fetchall()
            if len(recent) == size:
                return recent
        query = _OPEN + " AND (" + match + ")"

    rows: list[sqlite3.Row] = db.execute(
        f"""SELECT * FROM ({query}) WHERE bucket=? AND (created,operation)<(?,?)
        ORDER BY created DESC,operation DESC LIMIT ?""",  # noqa: S608
        (now, owner, *args, group, *position, size),
    ).fetchall()
    return rows


def operations(
    store: Store, principal: Principal, group: Group, cursor: str | None,
    limit: int,
) -> dict[str, object]:
    principal.require(store.id, write=True)
    scope = f"stages.{group}.{principal.purpose}.{int(principal.local)}"
    with store.transaction(write=True) as db:
        now = store.clock()
        position = page_position(db, principal, scope, cursor, now)
        rows = _operation_page(db, principal.owner_id, group, now, position, limit + 1)
        token = None
        if len(rows) > limit:
            last = rows[limit - 1]
            token = next_page(
                db, principal, scope, last["created"], last["operation"], now,
            )
        return {
            "items": [_summary(row, principal, now) for row in rows[:limit]],
            "next_cursor": token,
        }


def operation_info(
    store: Store, principal: Principal, operation: str,
) -> dict[str, object]:
    principal.require(store.id, write=True)
    with store.transaction() as db:
        now = store.clock()
        row = db.execute(_LIST + " AND o.id=?", (
            now, principal.owner_id, operation,
        )).fetchone()
        if row is None:
            raise LibraryError("LIBRARY_NOT_FOUND", 404)
        return _summary(row, principal, now)


def dismiss(store: Store, principal: Principal, operation: str) -> None:
    principal.require(store.id, write=True)
    with store.transaction(write=True) as db:
        if not db.execute(
            """UPDATE operations SET state='dismissed',reason=NULL
            WHERE owner=? AND id=? AND state='failed'""",
            (principal.owner_id, operation),
        ).rowcount:
            raise LibraryError("LIBRARY_NOT_FOUND", 404)


def load_stage(
    store: Store, principal: Principal, stage: str, *, allow_isolated: bool = False,
) -> tuple[sqlite3.Row, Candidate]:
    principal.require(store.id, write=True)
    with store.transaction() as db:
        row = active(db, principal.owner_id, stage, store.clock())
        if row["state"] == "isolated" and not (allow_isolated and principal.local):
            raise LibraryError("STAGE_RESTRICTED", 403)
        return row, candidate_for(db, row)


def _preview_markup(text: str, assets: list[Asset]) -> dict[str, object]:
    """只下发本单元中可保留的附件身份，不把外链目标传给渲染器。"""
    images, hidden = reading_markup(text)
    targets = {a.name: a.ref.id for a in assets
               if a.retainable and a.ref.role == "attachment"}
    result: dict[str, object] = {}
    if hidden:
        result["hidden_ranges"] = [{"start": a, "end": b} for a, b in hidden]
    alts = [
        {"start": img.start, "end": img.end, "alt": img.display_alt,
         **({"asset_id": targets[img.path]} if img.path in targets else {})}
        for row in images.values() for img in row
        if img.visible
    ]
    if alts:
        result["image_alts"] = alts
    return result


def preview(store: Store, principal: Principal, stage: str) -> dict[str, object]:
    with store.lock:
        _, item = load_stage(store, principal, stage, allow_isolated=True)
        holder = Holder("stage", stage)
        units: list[dict[str, object]] = []
        bodies = store.objects.read_many(holder, [unit.body for unit in item.units])
        for i, (unit, data) in enumerate(zip(item.units, bodies, strict=True)):
            text = data.decode()
            entry: dict[str, object] = {"ordinal": i, "text": text}
            if not item.decision.isolated:
                if item.format not in ("txt", "code") and ("<" in text or "[" in text):
                    entry.update(_preview_markup(text, unit.assets))
                entry.update(unit.model_dump(exclude={"reading"}))
                if unit.reading:
                    entry["block_count"] = len(unit.reading.blocks)
            units.append(entry)
        with connect(store.path) as db:
            now = store.clock()
            row = active(db, principal.owner_id, stage, now)
            result: dict[str, object] = {
                "stage_id": stage, "operation_id": row["op"], "state": row["state"],
                "state_version": row["version"], **timing(row, now),
                "snapshot": row["snapshot"], "policy_hash": row["policy"],
                "format": item.format, "units": units,
                "decision": item.decision.model_dump(),
            }
            if not item.decision.isolated:
                result.update(quality=item.quality, name=item.name)
            return result


@dataclass(frozen=True)
class Download:
    filename: str
    payload: bytes


def asset(
    store: Store, principal: Principal, stage: str, ref: str,
) -> Download:
    with store.lock:
        _, item = load_stage(store, principal, stage)
        for unit in item.units:
            for material in unit.assets:
                if material.ref.id == ref and material.retainable:
                    payload = store.objects.read(Holder("stage", stage), material.ref)
                    with connect(store.path) as db:
                        active(db, principal.owner_id, stage, store.clock())
                    return Download(material.name.split("/")[-1], payload)
        raise LibraryError("LIBRARY_NOT_FOUND", 404)


def _assemble(store: Store, stage: str, item: Candidate) -> Download:
    holder = Holder("stage", stage)
    filename = "document.txt" if item.format == "txt" else "document.md"
    if item.format != "code" and not any(
        a.ref.role == "attachment" for unit in item.units for a in unit.assets
    ):
        return Download(filename, store.objects.read(holder, item.units[0].body))
    files = []
    for unit in item.units:
        path = "files/" + unit.name if item.format == "code" else filename
        files.append((path, unit.body))
        files.extend(
            (a.name, a.ref) for a in unit.assets
            if a.ref.role == "attachment" and a.retainable
        )
    out = io.BytesIO()
    contents = store.objects.read_many(holder, [ref for _, ref in files])
    with ZipFile(out, "w", compression=ZIP_DEFLATED) as archive:
        # zip 迭代器会保留上一对值。单独取件，写完即释放大附件再读下一份。
        for path, _ in files:
            archive.writestr(path, next(contents))
    return Download("document.zip", out.getvalue())


def export(
    store: Store, principal: Principal, stage: str, key: str | None,
) -> Download:
    hashed = key_hash(key)
    owner = principal.owner_id
    with store.lock:
        _, item = load_stage(store, principal, stage)
        output = _assemble(store, stage, item)
        with store.transaction(write=True) as db:
            row = active(db, owner, stage, store.clock())
            fingerprint = digest(canonical([stage, row["snapshot"]]))
            if not replay(db, owner, "export", hashed, fingerprint):
                db.execute(
                    """UPDATE stages SET state='exported',version=version+1
                    WHERE id=? AND state='pending'""", (stage,),
                )
                record(db, owner, "export", hashed, fingerprint, stage,
                       {"state": "exported"})
            active(db, owner, stage, store.clock())
        return output
