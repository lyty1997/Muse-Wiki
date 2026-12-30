# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""把一次批准投影成可永久保留的材料。比较和提交使用同一个投影。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Annotated, Literal, Self

from pydantic import Field, JsonValue, model_validator

from .candidate import Candidate, Decision, Format, Unit
from .contracts import Contract, LibraryError, Principal, canonical, digest
from .journal import Id
from .staging import active, candidate_for

Hash = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]


class Collection(Contract):
    id: Id
    version: int = Field(ge=1, le=2**63 - 1)


class Choice(Contract):
    library_id: Id
    snapshot: Hash
    policy_hash: Hash
    policy_version: int = Field(ge=1)
    state_version: int = Field(ge=1)
    retained_ids: list[Id]
    collections: list[Collection]
    intent: Literal["new", "append"]
    source_id: Id | None = None
    expected_revision_id: Id | None = None

    @model_validator(mode="after")
    def consistent(self) -> Self:
        append = self.intent == "append"
        if append != bool(self.source_id) or append != bool(self.expected_revision_id):
            raise ValueError("追加必须指定来源和预期当前版本")
        if (
            len(set(self.retained_ids)) != len(self.retained_ids)
            or len({c.id for c in self.collections}) != len(self.collections)
        ):
            raise ValueError("清单中重复指定了材料或集合")
        return self


class Approval(Choice):
    confirmed: bool
    acknowledged_hashes: list[Hash]

    @model_validator(mode="after")
    def explicit(self) -> Self:
        if not self.confirmed:
            raise ValueError("未确认录入")
        return self

    def fingerprint(self, stage: str) -> str:
        return digest(canonical({
            **self.model_dump(), "stage": stage,
            "retained_ids": sorted(self.retained_ids),
            "acknowledged_hashes": sorted(self.acknowledged_hashes),
            "collections": sorted((c.id, c.version) for c in self.collections),
        }))


class Metadata(Contract):
    name: str
    format: Format
    format_version: Literal[1]
    decision: Decision
    quality: dict[str, JsonValue]
    input_kind: str


@dataclass(frozen=True)
class Selection:
    metadata: Metadata
    units: list[Unit]
    facets: dict[str, str]
    changed: list[str]
    same_hashes: list[str]
    generation: int

    @property
    def fingerprint(self) -> str:
        return digest(canonical(self.facets))


def _unit(unit: Unit, retained: set[str]) -> Unit:
    reading = unit.reading
    if not reading or reading.body_sha256 != unit.body.sha256:
        raise LibraryError("SNAPSHOT_CHANGED")
    assets = [a for a in unit.assets if a.ref.id in retained]
    originals = {a.ref.id for a in assets if a.ref.role == "original"}
    if any(
        not a.retainable
        or (a.requires_original and a.requires_original not in originals)
        for a in assets
    ):
        raise LibraryError("INVALID_RETENTION", 422)
    evidence = unit.evidence.copy()
    if not originals:
        for key in ("encoding", "bom_bytes", "lines"):
            evidence.pop(key, None)
    if not any(a.ref.role == "comparison" for a in assets):
        evidence.pop("conflict_lines", None)
    attachments = {a.name for a in assets if a.ref.role == "attachment"}
    blocks = [block.model_copy(update={
        "anchors": [a for a in block.anchors if a.kind != "attachment"
                    or a.detail.get("name") in attachments],
    }) for block in reading.blocks]
    return unit.model_copy(update={
        "assets": assets, "evidence": evidence,
        "reading": reading.model_copy(update={"blocks": blocks}),
    })


def _materials(unit: Unit) -> list[dict[str, object]]:
    """同一原件在新暂存中获得新引用，依赖关系用同单元内序号比较。"""
    ordinal = {a.ref.id: i for i, a in enumerate(unit.assets)}
    return [
        {
            **a.model_dump(exclude={"ref", "requires_original"}),
            "ref": a.ref.model_dump(exclude={"id"}),
            "requires_original": (
                ordinal[a.requires_original] if a.requires_original else None
            ),
        } for a in unit.assets
    ]


def revision_facets(meta: Metadata, units: Iterable[Unit]) -> dict[str, str]:
    """顺序消费一次。字节与 canonical([...]) 一致，不构造整份阅读树的副本。"""
    arrays = {
        key: hashlib.sha256(b"[")
        for key in ("body", "materials", "missing", "evidence")
    }
    for i, unit in enumerate(units):
        if i:
            for field in arrays.values():
                field.update(b",")
        arrays["body"].update(canonical((unit.name, unit.body.sha256, unit.body.size)))
        arrays["materials"].update(canonical(_materials(unit)))
        arrays["missing"].update(canonical(unit.missing))
        reading = unit.reading.model_dump() if unit.reading else None
        arrays["evidence"].update(canonical((unit.evidence, reading)))
    for field in arrays.values():
        field.update(b"]")
    return {
        "format": digest(canonical([
            meta.name, meta.format, meta.format_version, meta.input_kind,
        ])),
        **{key: value.hexdigest() for key, value in arrays.items()},
        "quality": digest(canonical(meta.quality)),
        "check": digest(canonical(meta.decision.model_dump(exclude={"policy"}))),
        "policy": digest(canonical(meta.decision.policy.model_dump())),
    }


def candidate(
    db: sqlite3.Connection, principal: Principal, stage: str,
    choice: Choice, now: float,
) -> Candidate:
    principal.require(choice.library_id, write=True)
    row = active(db, principal.owner_id, stage, now)
    if row["state"] not in ("pending", "exported"):
        raise LibraryError("STAGE_RESTRICTED", 403)
    item = candidate_for(db, row)
    if (
        row["snapshot"] != choice.snapshot or row["policy"] != choice.policy_hash
        or row["version"] != choice.state_version
        or item.decision.policy.version != choice.policy_version
    ):
        raise LibraryError("SNAPSHOT_CHANGED")
    return item


def select(
    db: sqlite3.Connection, principal: Principal, item: Candidate, choice: Choice,
) -> Selection:
    for start in range(0, len(choice.collections), 256):
        # 每对只可能命中一个主键。以请求清单驱动点查，不把库内整批记录复制回来。
        batch = choice.collections[start:start + 256]
        pairs = [value for c in batch for value in (c.id, c.version)]
        marks = ",".join(["(?,?)"] * len(batch))
        matched = db.execute(
            f"""WITH requested(id,version) AS (VALUES {marks})
            SELECT count(*) FROM requested r CROSS JOIN collections c
            ON c.id=r.id AND c.version=r.version
            WHERE c.owner=? AND c.library=?""",  # noqa: S608
            (*pairs, principal.owner_id, choice.library_id),
        ).fetchone()[0]
        if matched != len(batch):
            raise LibraryError("COLLECTION_CHANGED")
    retained = set(choice.retained_ids)
    if not retained.issubset(a.ref.id for u in item.units for a in u.assets):
        raise LibraryError("INVALID_RETENTION", 422)
    units = [_unit(u, retained) for u in item.units]
    metadata = Metadata(
        name=item.name, format=item.format, format_version=item.format_version,
        decision=item.decision, quality=item.quality,
        input_kind=str(item.provenance["kind"]),
    )
    facets = revision_facets(metadata, units)
    previous: dict[str, str] = {}
    generation = 0
    if choice.intent == "append":
        row = db.execute(
            """SELECT s.generation,r.facets,r.metadata,r.fingerprint
            FROM sources s JOIN revisions r
            ON r.source=s.id AND r.id=s.current_revision_id
            WHERE s.id=? AND r.id=? AND s.owner=? AND s.library=?
            AND NOT EXISTS (SELECT 1 FROM restrictions WHERE source=s.id)""",
            (choice.source_id, choice.expected_revision_id, principal.owner_id,
             choice.library_id),
        ).fetchone()
        if not row:
            raise LibraryError("REVISION_CHANGED")
        generation = row["generation"]
        previous = json.loads(row["facets"])
        if digest(canonical(previous)) != row["fingerprint"]:
            raise LibraryError("LIBRARY_STORAGE_INVALID", 503)
        prior_policy = Metadata.model_validate_json(row["metadata"]).decision.policy
        if prior_policy.local_only and not item.decision.policy.local_only:
            raise LibraryError("POLICY_RESTRICTED", 403)
    saved = {r.sha256 for r in item.refs if r.role == "body" or r.id in retained}
    dropped = {r.sha256 for r in item.refs if r.role != "body" and r.id not in retained}
    return Selection(
        metadata, units, facets,
        sorted(k for k in facets.keys() | previous.keys()
               if facets.get(k) != previous.get(k)),
        sorted(saved & dropped), generation,
    )
