# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""当前来源页与固定修订的回读。所有出口独立核对身份、限制和所属关系。"""

from __future__ import annotations

import json
import sqlite3
from bisect import bisect_left
from collections import deque
from contextlib import closing
from typing import Literal

from pydantic import JsonValue

from docrestore.output.html_visibility import overlaps
from docrestore.output.markdown_refs import ReadingDocument, ReadingImage

from .candidate import Format, Unit
from .contracts import LibraryError, Principal
from .decisions import next_page, page_position
from .grants import require_scope, scope as read_scope
from .objects import Holder
from .schema import connect
from .selection import Metadata
from .spans import Anchor, Block, Span
from .stage_views import Download
from .staging import timestamp
from .store import Store

AssetRole = Literal["original", "attachment", "comparison", "preview"]


def missing() -> LibraryError:
    return LibraryError("LIBRARY_NOT_FOUND", 404)


def visible(
    db: sqlite3.Connection, principal: Principal, source: str,
) -> sqlite3.Row:
    row: sqlite3.Row | None = db.execute(
        """SELECT * FROM sources s WHERE id=? AND owner=? AND library=?
        AND NOT EXISTS (SELECT 1 FROM restrictions WHERE source=s.id)""",
        (source, principal.owner_id, principal.library_id),
    ).fetchone()
    if row is None:
        raise missing()
    return row


def _version(
    db: sqlite3.Connection, principal: Principal, source: str, revision: str,
) -> tuple[sqlite3.Row, Metadata]:
    row = visible(db, principal, source)
    if revision != row["current_revision_id"] and principal.purpose != "workbench":
        raise missing()
    result = db.execute(
        "SELECT metadata FROM revisions WHERE id=? AND source=?",
        (revision, source),
    ).fetchone()
    if not result:
        raise missing()
    return row, Metadata.model_validate_json(result[0])


def _summaries(
    db: sqlite3.Connection, principal: Principal, rows: list[sqlite3.Row],
) -> list[dict[str, object]]:
    """只展开本页的当前修订，受控范围不读取工作台专有字段。"""
    if not rows:
        return []
    jobs: dict[str, list[dict[str, object]]] = {}
    collections: dict[str, list[str]] = {}
    if principal.purpose == "workbench":
        marks = ",".join("?" for _ in rows)
        # 页面上限 100。修订 ID 在库内唯一，仍要核对作业登记的来源。
        current = {r["current_revision_id"]: r["id"] for r in rows}
        for job in db.execute(
            f"""SELECT source,revision,kind,state,attempt,reason FROM jobs
            WHERE revision IN ({marks}) AND state<>'superseded'
            ORDER BY kind""", tuple(current),  # noqa: S608
        ):
            if current[job["revision"]] == job["source"]:
                jobs.setdefault(job["source"], []).append({
                    key: job[key] for key in ("kind", "state", "attempt", "reason")
                })
        for key, collection in db.execute(
            f"""SELECT m.source,c.id FROM memberships m
            JOIN collections c ON m.collection=c.id
            WHERE m.source IN ({marks}) AND c.library=? AND c.owner=?
            ORDER BY m.source,c.id""",  # noqa: S608
            (*current.values(), principal.library_id, principal.owner_id),
        ):
            collections.setdefault(key, []).append(collection)
    return [{
        "source_id": row["id"], "name": row["name"],
        "current_revision_id": row["current_revision_id"],
        "created_at": timestamp(row["created"]), "jobs": jobs.get(row["id"], []),
        "collections": collections.get(row["id"], []),
    } for row in rows]


def entries(
    store: Store, principal: Principal, library: str, cursor: str | None, limit: int,
) -> dict[str, object]:
    principal.require(store.id)
    principal.require(library)
    # 受控身份只能看到一个来源，永远不需要登记下一页游标。
    with store.lock, connect(store.path, write=principal.purpose == "workbench") as db:
        store.journal.guard(db)
        now = store.clock()
        only = read_scope(db, principal, now)
        scope = f"entries:{principal.purpose}:{principal.grant_id}"
        start = page_position(db, principal, scope, cursor, now)
        constraint = "AND s.id=?" if only is not None else ""
        permitted = (only,) if only is not None else ()
        rows = db.execute(
            f"""SELECT * FROM sources s WHERE owner=? AND library=? {constraint}
            AND NOT EXISTS (SELECT 1 FROM restrictions WHERE source=s.id)
            AND (created,id)<(?,?) ORDER BY created DESC,id DESC LIMIT ?""",  # noqa: S608
            (principal.owner_id, library, *permitted, *start, limit + 1),
        ).fetchall()
        token = None
        if len(rows) > limit:
            last = rows[limit - 1]
            token = next_page(db, principal, scope, last["created"], last["id"], now)
        collections = [] if only is not None else [dict(c) for c in db.execute(
            """SELECT id,name,version FROM collections WHERE owner=? AND library=?
            ORDER BY name,id""", (principal.owner_id, library),
        )]
        items = _summaries(db, principal, rows[:limit])
        read_scope(db, principal, store.clock())
        return {"items": items, "next_cursor": token, "collections": collections}


def info(store: Store, principal: Principal, source: str) -> dict[str, object]:
    principal.require(store.id)
    with store.lock, connect(store.path) as db:
        store.journal.guard(db)
        require_scope(db, principal, source, store.clock())
        row = visible(db, principal, source)
        if principal.purpose == "workbench":
            # 按登记逆序交付完整版本链，只有当前版需要展开质量报告等元数据。
            versions = db.execute(
                """SELECT id,parent,created,CASE WHEN id=? THEN metadata END AS metadata
                FROM revisions WHERE source=? ORDER BY rowid DESC""",
                (row["current_revision_id"], source),
            ).fetchall()
        else:
            versions = db.execute(
                """SELECT id,parent,created,metadata FROM revisions
                WHERE source=? AND id=?""", (source, row["current_revision_id"]),
            ).fetchall()
        summary, = _summaries(db, principal, [row])
        require_scope(db, principal, source, store.clock())
        return {
            **summary,
            "metadata": Metadata.model_validate_json(next(
                v["metadata"] for v in versions if v["id"] == row["current_revision_id"]
            )).model_dump(),
            "revisions": [{
                "revision_id": v["id"], "created_at": timestamp(v["created"]),
                "parent": v["parent"] if principal.purpose == "workbench" else None,
            } for v in versions],
        }


def _image_nodes(
    block: Block, anchors: list[sqlite3.Row], images: dict[int, list[ReadingImage]],
) -> list[dict[str, object]]:
    """按块、原文行和名称逐次消费附件锚点。缺件不暴露引用目标。"""
    targets: dict[tuple[int, str], deque[str]] = {}
    for r, a in zip(anchors, block.anchors, strict=True):
        name = a.detail.get("name")
        if a.kind == "attachment" and isinstance(name, str):
            targets.setdefault((a.span.first_line, name), deque()).append(r["id"])
    nodes: list[dict[str, object]] = []
    span = block.span
    for line in range(span.first_line, span.last_line + 1):
        for image in images.get(line, []):
            if not span.start <= image.start < image.end <= span.end:
                continue
            matches = targets.get((line, image.path))
            target = matches.popleft() if matches else None
            # 隐藏节点也必须消费自己的锚点，同一行后续同名图片才能对应正确。
            if not image.visible:
                continue
            node: dict[str, object] = {
                "start": image.start, "end": image.end, "alt": image.display_alt,
            }
            if target:
                node["anchor_id"] = target
            nodes.append(node)
    return nodes


def _block(
    row: sqlite3.Row, data: bytes, anchors: list[sqlite3.Row],
    images: dict[int, list[ReadingImage]], hidden: list[tuple[int, int]],
) -> tuple[dict[str, object], Span]:
    decoded = [Anchor.model_validate_json(a["payload"]) for a in anchors]
    block = Block.model_validate({**json.loads(row["payload"]), "anchors": decoded})
    span = block.span
    if span.end > len(data):
        raise LibraryError("LIBRARY_STORAGE_INVALID", 503)
    try:
        text = data[span.start:span.end].decode()
    except UnicodeDecodeError:
        raise LibraryError("LIBRARY_STORAGE_INVALID", 503) from None
    nodes = _image_nodes(block, anchors, images) if images else []
    # 容器可能始于上一个块，单块回读也需获得完整的可见性判断。
    first = max(0, bisect_left(hidden, (span.start,)) - 1)
    ranges = [
        {"start": max(start, span.start), "end": min(end, span.end)}
        for start, end in hidden[first:bisect_left(hidden, (span.end,))]
        if end > span.start
    ]
    return {
        **block.model_dump(exclude={"anchors"}),
        **({"image_nodes": nodes} if nodes else {}),
        **({"hidden_ranges": ranges} if ranges else {}),
        "block_id": row["id"], "unit_id": row["unit"], "position": row["position"],
        "parent_id": row["parent"], "text": text,
        "anchors": [{"anchor_id": r["id"], **a.model_dump()}
                    for r, a in zip(anchors, decoded, strict=True)],
    }, span


def _page_evidence(unit: Unit, spans: list[Span]) -> dict[str, JsonValue]:
    """只交付本页的行、页和行框，保留完整单元内的原始坐标。"""
    result = unit.evidence.copy()
    first = min(s.first_line for s in spans)
    last = max(s.last_line for s in spans)
    lines = result.get("lines")
    if isinstance(lines, list):
        result.update(first_line=first, lines=lines[first - 1:last])
    pages = result.get("pages")
    if isinstance(pages, list):
        start, end = min(s.start for s in spans), max(s.end for s in spans)
        result["pages"] = [
            p for p in pages if isinstance(p, dict)
            and isinstance(lo := p.get("start"), int) and lo < end
            and isinstance(hi := p.get("end"), int) and hi > start
        ]
    boxes = result.get("boxes")
    if isinstance(boxes, list):
        visible = [
            b for b in boxes if isinstance(b, dict)
            and isinstance(line := b.get("line"), int) and first <= line <= last
        ]
        result["boxes"] = list(visible)
        sources = {b["page"] for b in visible if isinstance(b.get("page"), str)}
        numbers = {b["line_no"] for b in visible if isinstance(b.get("line_no"), int)}
        ranges = result.get("source_ranges")
        if isinstance(ranges, list):
            result["source_ranges"] = [
                r for r in ranges if isinstance(r, dict) and r.get("page") in sources
            ]
        conflicts = result.get("conflict_lines")
        if isinstance(conflicts, list):
            result["conflict_lines"] = [
                n for n in conflicts if isinstance(n, int) and n in numbers
            ]
    return result


def _anchors(
    db: sqlite3.Connection, revision: str, rows: list[sqlite3.Row],
) -> dict[str, list[sqlite3.Row]]:
    """只读本页的锚点，不含探测下一页的那一块。"""
    owners = {row["id"]: row["unit"] for row in rows}
    marks = ",".join("?" for _ in owners)
    anchors: dict[str, list[sqlite3.Row]] = {}
    for row in db.execute(
        f"""SELECT id,block,unit,ordinal,payload FROM anchors
        WHERE revision=? AND block IN ({marks}) ORDER BY block,ordinal""",  # noqa: S608
        (revision, *owners),
    ):
        group = anchors.setdefault(row["block"], [])
        if owners[row["block"]] != row["unit"] or row["ordinal"] != len(group):
            raise LibraryError("LIBRARY_STORAGE_INVALID", 503)
        group.append(row)
    if len(anchors) != len(rows):
        raise LibraryError("LIBRARY_STORAGE_INVALID", 503)
    return anchors


def _project_unit(
    data: bytes, rows: list[sqlite3.Row], anchors: dict[str, list[sqlite3.Row]],
    *, project: bool, outline: bool,
) -> tuple[dict[str, dict[str, object]], dict[str, str], dict[str, Span]]:
    """同一单元的阅读块和目录共享一次语法解析，返回后释放整篇投影。"""
    images: dict[int, list[ReadingImage]] = {}
    hidden: list[tuple[int, int]] = []
    body: list[tuple[int, int]] = []
    excluded: list[tuple[int, int]] = []
    if project and (outline or b"<" in data or b"[" in data):
        document = ReadingDocument(data.decode())
        images, hidden = document.markup()
        if outline:
            body, excluded = document.body_ranges(), document.non_body()
    parts, titles, spans = {}, {}, {}
    for row in rows:
        key = row["id"]
        part, span = _block(row, data, anchors[key], images, hidden)
        if outline and part["kind"] == "heading":
            titles[key] = _chapter_title(part, span, body, excluded)
        parts[key], spans[key] = part, span
    return parts, titles, spans


def _page_units(
    db: sqlite3.Connection, store: Store, principal: Principal, revision: str,
    rows: list[sqlite3.Row], *, fmt: Format, context: int | None = None,
) -> tuple[list[dict[str, object]], list[dict[str, object]], dict[str, str]]:
    """按单元处理本页，避免按块复制清单或同时缓存多份完整正文。"""
    if not rows:
        return [], [], {}
    anchors = _anchors(db, revision, rows)
    headings = {row["id"] for row in rows[:context or 0]}
    project = principal.purpose == "workbench" or context is not None
    grouped: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        grouped.setdefault(row["unit"], []).append(row)
    units: dict[str, dict[str, object]] = {}
    parts: dict[str, dict[str, object]] = {}
    titles: dict[str, str] = {}
    # 同一事务确认分册、角色、持有人、文件大小及可读状态。清单按单元流式读取。
    marks = ",".join("?" for _ in grouped)
    manifests = db.execute(
        f"""SELECT u.id,u.ordinal,u.payload,a.ref,a.digest,o.size,f.expires FROM units u
        LEFT JOIN artifacts a ON a.revision=u.revision AND a.unit=u.id AND a.role='body'
        LEFT JOIN refs f ON f.id=a.ref AND f.digest=a.digest AND f.role=a.role
            AND f.scope='revision' AND f.holder=u.revision
        LEFT JOIN objects o ON o.digest=f.digest AND o.state='ready'
        WHERE u.revision=? AND u.id IN ({marks})""",  # noqa: S608
        (revision, *grouped),
    )
    with closing(manifests):
        for manifest in manifests:
            key = manifest["id"]
            if key in units:
                raise LibraryError("LIBRARY_STORAGE_INVALID", 503)
            unit = Unit.model_validate_json(manifest["payload"])
            expires = manifest["expires"]
            if (
                manifest["ref"] != unit.body.id
                or manifest["digest"] != unit.body.sha256
                or manifest["size"] != unit.body.size
                or (expires is not None and expires <= store.clock())
            ):
                raise missing()
            data = store.objects.verify(unit.body)
            projected, names, positions = _project_unit(
                data, grouped[key], anchors,
                project=project and fmt not in ("txt", "code"),
                outline=context is not None and any(
                    json.loads(r["payload"])["kind"] == "heading" for r in grouped[key]
                ),
            )
            parts.update(projected)
            titles.update(names)
            spans = [span for uid, span in positions.items() if uid not in headings]
            del data
            units[key] = {
                "unit_id": key, "ordinal": manifest["ordinal"],
                "name": unit.name, "body": unit.body.model_dump(),
                "missing": unit.missing, "evidence": _page_evidence(unit, spans),
                "assets": [a.model_dump() for a in unit.assets]
                if principal.purpose == "workbench" else [],
            }
    if len(units) != len(grouped):
        raise LibraryError("LIBRARY_STORAGE_INVALID", 503)
    return [units[key] for key in grouped], [parts[row["id"]] for row in rows], titles


def _chapter_path(
    db: sqlite3.Connection, first: sqlite3.Row,
) -> list[sqlite3.Row]:
    """以单元内的标题序号批取祖先，逐层验证已落库的父链。"""
    payload = json.loads(first["payload"])
    parents: list[int] = payload["headings"]
    if not parents:
        if first["parent"] is not None:
            raise LibraryError("LIBRARY_STORAGE_INVALID", 503)
        return []
    if len(parents) > 6 or parents != sorted(set(parents)):
        raise LibraryError("LIBRARY_STORAGE_INVALID", 503)
    base = first["position"] - payload["ordinal"]
    marks = ",".join("?" for _ in parents)
    rows = db.execute(
        f"""SELECT * FROM blocks WHERE revision=? AND unit=? AND position<?
        AND position IN ({marks}) ORDER BY position""",  # noqa: S608
        (first["revision"], first["unit"], first["position"],
         *(base + n for n in parents)),
    ).fetchall()
    parent = None
    if len(rows) != len(parents):
        raise LibraryError("LIBRARY_STORAGE_INVALID", 503)
    for i, row in enumerate(rows):
        data = json.loads(row["payload"])
        if (data["kind"] != "heading" or data["ordinal"] != parents[i]
                or data["headings"] != parents[:i] or row["parent"] != parent):
            raise LibraryError("LIBRARY_STORAGE_INVALID", 503)
        parent = row["id"]
    if first["parent"] != parent:
        raise LibraryError("LIBRARY_STORAGE_INVALID", 503)
    return rows


def _chapter(
    db: sqlite3.Connection, revision: str, around: str, limit: int,
) -> tuple[list[sqlite3.Row], str | None, str | None]:
    """窗口按版本位置对齐，在文件和标题处截断。只额外探测左右各一个块。"""
    position = 0
    if around != "first":
        target = db.execute(
            "SELECT position FROM blocks WHERE revision=? AND id=? AND position>=0",
            (revision, around),
        ).fetchone()
        if target is None:
            raise missing()
        position = target["position"]
    start = position - position % limit
    lower = max(0, start - 1)
    rows = db.execute(
        """SELECT * FROM blocks WHERE revision=? AND position BETWEEN ? AND ?
        ORDER BY position""", (revision, lower, start + limit),
    ).fetchall()
    if (len(rows) <= position - lower
            or any(r["position"] != lower + i for i, r in enumerate(rows))):
        raise LibraryError("LIBRARY_STORAGE_INVALID", 503)
    left = start - lower
    right = min(len(rows), left + limit)
    for i in range(left + 1, right):
        if (rows[i]["unit"] != rows[i - 1]["unit"]
                or json.loads(rows[i]["payload"])["kind"] == "heading"):
            if i > position - lower:
                right = i
                break
            left = i
    return (rows[left:right], rows[left - 1]["id"] if left else None,
            rows[right]["id"] if right < len(rows) else None)


def _chapter_title(
    part: dict[str, object], span: Span,
    body: list[tuple[int, int]], excluded: list[tuple[int, int]],
) -> str:
    """目录也按本块原始字节投影。祖先标题不一定随当前窗口返回给阅读器。"""
    text = str(part["text"])
    images = part.get("image_nodes", [])
    if not isinstance(images, list):
        raise LibraryError("LIBRARY_STORAGE_INVALID", 503)
    first = max(0, bisect_left(excluded, (span.start,)) - 1)
    edits = {(max(a, span.start), min(b, span.end)): b""
             for a, b in excluded[first:bisect_left(excluded, (span.end,))]
             if b > span.start}
    # 可见 HTML 图片也占用一个标签范围，用其可见图注替代。
    edits.update({(n["start"], n["end"]): n["alt"].encode() for n in images})
    data = text.encode()
    base = cursor = span.start
    title = bytearray()
    content = False
    edits[span.end, span.end] = b""
    for (start, end), replacement in sorted(edits.items()):
        segment = data[cursor - base:start - base]
        if replacement.strip() or (overlaps(body, cursor, start) and segment.strip()):
            content = True
        title.extend(segment)
        title.extend(replacement)
        cursor = end
    return title.decode() if content else ""


def _outline(
    parts: list[dict[str, object]], context: int, visible: dict[str, str],
) -> list[dict[str, object]]:
    """核对页内每一条父链，不能只核对当前页的第一块。"""
    titles: dict[int, str] = {}
    outline = []
    for index, part in enumerate(parts):
        ordinal = part["ordinal"]
        ancestors = part["headings"]
        if not isinstance(ordinal, int) or not isinstance(ancestors, list):
            raise LibraryError("LIBRARY_STORAGE_INVALID", 503)
        expected = ancestors[-1] if ancestors else None
        if (ancestors != list(titles)[:len(ancestors)]
                or part["parent"] != expected
                or part["parent_id"] != (
                    titles[expected] if expected is not None else None
                )
                or (index >= context and len(ancestors) < context)):
            raise LibraryError("LIBRARY_STORAGE_INVALID", 503)
        if part["kind"] == "heading":
            titles[ordinal] = str(part["block_id"])
            title = visible[titles[ordinal]]
            if title.strip():
                outline.append({"block_id": part["block_id"], "title": title,
                                "level": len(ancestors) + 1})
    return outline


def blocks(
    store: Store, principal: Principal, source: str, revision: str,
    block_id: str | None, cursor: str | None, limit: int,
    around: str | None = None,
) -> dict[str, object]:
    principal.require(store.id)
    if sum(v is not None for v in (block_id, cursor, around)) > 1:
        raise LibraryError("INVALID_CURSOR")
    # 点查不产生游标，无需抢占 SQLite 写锁。
    writable = block_id is None and around is None
    with store.lock, connect(store.path, write=writable) as db:
        store.journal.guard(db)
        now = store.clock()
        require_scope(db, principal, source, now)
        row, meta = _version(db, principal, source, revision)
        scope = f"blocks:{principal.grant_id}:{source}:{revision}"
        position, _ = page_position(db, principal, scope, cursor, now)
        extra: dict[str, object] = {}
        ancestors: list[sqlite3.Row] = []
        if around is not None:
            rows, prev, following = _chapter(db, revision, around, limit)
            ancestors = _chapter_path(db, rows[0])
            extra.update(previous_block_id=prev, next_block_id=following)
        elif block_id is not None:
            rows = db.execute(
                "SELECT * FROM blocks WHERE id=? AND revision=? AND position>=0",
                (block_id, revision),
            ).fetchall()
            if not rows:
                raise missing()
        else:
            rows = db.execute(
                """SELECT * FROM blocks WHERE revision=? AND position>?
                ORDER BY position LIMIT ?""",
                (revision, -1 if cursor is None else position, limit + 1),
            ).fetchall()
        token = None
        if len(rows) > limit:
            last = rows[limit - 1]
            token = next_page(db, principal, scope, last["position"], last["id"], now)
        units, parts, titles = _page_units(
            db, store, principal, revision, ancestors + rows[:limit],
            fmt=meta.format, context=len(ancestors) if around is not None else None,
        )
        if around is not None:
            extra["chapters"] = _outline(parts, len(ancestors), titles)
            parts = parts[len(ancestors):]
            if principal.purpose != "workbench":
                for part in parts:
                    part.pop("image_nodes", None)
                    part.pop("hidden_ranges", None)
        require_scope(db, principal, source, store.clock())
        return {
            "source_id": source, "revision_id": revision,
            "current": revision == row["current_revision_id"],
            "metadata": meta.model_dump(), "units": units,
            "blocks": parts, "next_cursor": token, **extra,
        }


def asset(
    store: Store, principal: Principal, source: str, revision: str,
    ref: str, role: AssetRole,
) -> Download:
    principal.require(store.id, write=True)
    with store.lock, connect(store.path) as db:
        store.journal.guard(db)
        _version(db, principal, source, revision)
        result = db.execute(
            """SELECT u.payload,a.digest FROM artifacts a JOIN units u
            ON u.id=a.unit AND u.revision=a.revision
            WHERE a.revision=? AND a.ref=? AND a.role=?""", (revision, ref, role),
        ).fetchone()
        if result:
            for material in Unit.model_validate_json(result[0]).assets:
                candidate = material.ref
                if (
                    candidate.id == ref and candidate.role == role
                    and candidate.sha256 == result[1] and material.retainable
                ):
                    return Download(
                        material.name.split("/")[-1],
                        store.objects.read(Holder("revision", revision), candidate),
                    )
        raise missing()
