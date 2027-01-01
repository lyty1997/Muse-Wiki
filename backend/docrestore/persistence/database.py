# Copyright 2026 @lyty1997
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# This file contains material from the public DocRestore baseline at
# 19ca6b1444758d076d5c3e66b78f68d0066a4694. Original portions remain under Apache-2.0.
# DocRestore Pro modified this file after 2026-07-03.

"""SQLite 持久化层：任务与结果的 CRUD 操作"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sqlite3
from collections.abc import AsyncIterator, Callable, Collection, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from itertools import groupby
from pathlib import Path
from typing import Annotated, Any, TypeAlias

import aiosqlite
from pydantic import Field, TypeAdapter

from docrestore.models import PipelineWarning
from docrestore.pipeline.objectives import Schedule
from docrestore.pipeline.config import (
    CodeRestoreConfig,
    LLMConfig,
    OCRConfig,
    PIIConfig,
    PowerPointRestoreConfig,
)

logger = logging.getLogger(__name__)
_REPORTS = TypeAdapter(set[str])
_PAGE_KEYS = TypeAdapter(set[Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]])
_PREVIEW_PAGES = TypeAdapter(dict[str, str])
_ResultValues: TypeAlias = tuple[str, str, str, str, str, str | None, str | None]
_ResultInput: TypeAlias = (
    tuple[str, str, str] | tuple[str, str, str, str]
    | tuple[str, str, str, str, str] | tuple[str, str, str, str, str, str | None]
    | _ResultValues
)


# ── 建表 SQL ──────────────────────────────────────────────
# llm/ocr/pii/code 列存完整 Config JSON 快照。

_CREATE_TASKS = """\
CREATE TABLE IF NOT EXISTS tasks (
    task_id      TEXT PRIMARY KEY,
    status       TEXT NOT NULL DEFAULT 'pending',
    image_dir    TEXT NOT NULL,
    output_dir   TEXT NOT NULL,
    llm          TEXT,
    ocr          TEXT,
    pii          TEXT,
    code         TEXT,
    ppt          TEXT,
    error        TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    output_superseded INTEGER NOT NULL DEFAULT 0,
    output_claimed INTEGER NOT NULL DEFAULT 1,
    published_reports TEXT,
    output_root TEXT,
    schedule TEXT
)"""

_CREATE_TASKS_IDX_STATUS = (
    "CREATE INDEX IF NOT EXISTS idx_tasks_status_created_id "
    "ON tasks(status, created_at, task_id)"
)
_CREATE_TASKS_IDX_CREATED = (
    "CREATE INDEX IF NOT EXISTS idx_tasks_created_id ON tasks(created_at, task_id)"
)

_CREATE_RESULTS = """\
CREATE TABLE IF NOT EXISTS task_results (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
    output_path TEXT NOT NULL,
    doc_title   TEXT NOT NULL DEFAULT '',
    doc_dir     TEXT NOT NULL DEFAULT '',
    error       TEXT NOT NULL DEFAULT '',
    warnings    TEXT NOT NULL DEFAULT '[]',
    preview_pages TEXT,
    page_keys TEXT
)"""

_INSERT_RESULT = """\
INSERT INTO task_results
    (task_id, output_path, doc_title, doc_dir, error, warnings,
     preview_pages, page_keys)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)"""

_CREATE_RESULTS_IDX = (
    "CREATE INDEX IF NOT EXISTS idx_results_task ON task_results(task_id)"
)

_CREATE_EXCLUSIONS = """\
CREATE TABLE IF NOT EXISTS task_output_exclusions (
    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
    prefix TEXT NOT NULL,
    PRIMARY KEY(task_id, prefix)
)"""

_TEXT_ORDER = "typeof(created_at)='text' AND typeof(task_id)='text'"

# 参数是本库 TEXT 原样取出的字节。SQLite 3.45.1 的 CAST(? AS TEXT) 会将绑定的
# UTF-16 字节按 UTF-8 再转码。拼接空文本在库内保留原字节，表达式也没有类型亲和性，
# 相同时间的记录仍可用联合索引第二列定位。游标和分册、失效前缀的关联键必须一致。
_HISTORY_TEXT_KEY = "(? || '')"


def _history_fields(fields: str) -> str:
    """逐行解码 TEXT。类型异常时只取类型名，不把旧表的 BLOB 误认成有效文本。"""
    columns = []
    for name in fields.split():
        if name in {"output_superseded", "output_claimed"}:
            columns.append(
                f"CASE WHEN {name} IN (0,1) THEN {name} ELSE typeof({name}) END",
            )
        else:
            # 三个可单独拒读的 JSON 列交给分册解析器。空字节串不能解析为合法 JSON，
            # 也不会被当成旧记录缺省的 NULL。
            soft = name in {"warnings", "preview_pages", "page_keys"}
            invalid = "X''" if soft else f"typeof({name})"
            columns.append(
                f"CASE WHEN typeof({name})='blob' THEN {invalid} "
                f"ELSE CAST({name} AS BLOB) END",
            )
    return ", ".join(columns)


# 所有任务登记都带上未过滤的前缀总数，避免错型或漏读的前缀被当成空集合。
_EXCLUSION_COUNT = (
    "(SELECT COUNT(*) FROM task_output_exclusions e WHERE e.task_id=t.task_id)"
)
_UNIT_COUNT = "(SELECT COUNT(*) FROM task_results r WHERE r.task_id=t.task_id)"
_TASK_FIELDS = _history_fields("""
    task_id status image_dir output_dir llm ocr pii code error created_at updated_at
    ppt output_superseded output_claimed published_reports output_root schedule
""") + ", " + _EXCLUSION_COUNT
# 统一标记历史游标附加列，登记增加配置列时不能移位读取撤销记录或分册数。
_EXCLUDED = 17
_RESULT_COUNT = _EXCLUDED + 1
_VALID_ORDER = _RESULT_COUNT + 1
_HAS_NULL = _VALID_ORDER + 1
_RESULT_FIELDS = _history_fields("""
    task_id output_path doc_title doc_dir error warnings preview_pages page_keys
""")


def _decoded(row: aiosqlite.Row, encoding: str) -> tuple[Any, ...]:
    values = []
    for value in row:
        if isinstance(value, str):
            raise ValueError("历史记录的字段类型或归属标记错误")
        values.append(value.decode(encoding) if isinstance(value, bytes) else value)
    return tuple(values)


async def _read_exclusions(
    db: aiosqlite.Connection, rows: Sequence[aiosqlite.Row],
) -> dict[bytes, set[bytes]]:
    """在登记的读锁内按原始键取文本前缀，锁外再逐任务核对条数和编码。"""
    excluded: dict[bytes, set[bytes]] = {row[0]: set() for row in rows}
    ids = tuple(row[0] for row in rows if row[_EXCLUDED])
    if ids:
        marks = ",".join(_HISTORY_TEXT_KEY for _ in ids)
        sql = f"""SELECT CAST(task_id AS BLOB), CAST(prefix AS BLOB)
                  FROM task_output_exclusions
                  WHERE task_id IN ({marks}) AND typeof(prefix)='text'"""  # noqa: S608
        for key, prefix in await db.execute_fetchall(sql, ids):
            excluded[key].add(prefix)
    return excluded


def _owner_time(value: str) -> str:
    """内存按 ISO 解析后重新序列化，旧库的等价时间写法不能导致误判。"""
    try:
        return datetime.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        # 无法确定先后时交给归属检查保守处理。
        return value


def _clean_configs(
    rows: list[aiosqlite.Row], encoding: str,
) -> tuple[list[tuple[str, int]], int]:
    """仅返回需要写回的脱敏配置和坏行计数。诊断不携带原始配置。"""
    updates = []
    skipped = 0
    for rowid, raw in rows:
        try:
            data = json.loads(raw.decode(encoding))
        except (ValueError, RecursionError):
            skipped += 1
            if "api_key".encode(encoding) in raw:
                logger.warning(
                    "scrub: tasks.llm JSON 损坏无法清洗，疑似残留明文 "
                    "api_key rowid=%s", rowid,
                )
            continue
        if isinstance(data, dict) and data.get("api_key"):
            data.pop("api_key")
            updates.append((json.dumps(data, ensure_ascii=False), rowid))
    return updates, skipped


def _legacy_roots(
    rows: Iterable[aiosqlite.Row | tuple[str, str]],
) -> frozenset[str]:
    """仅按完整分册后缀核对旧成稿。相互矛盾时不得按行序猜测整树归属。"""
    roots = set()
    for row in rows:
        output_path, doc_dir = row[-2:]
        if not isinstance(output_path, str) or not isinstance(doc_dir, str):
            continue
        path, rel = Path(output_path), Path(doc_dir)
        if not path.is_absolute() or rel.is_absolute() or ".." in rel.parts:
            continue
        suffix = rel / "document.md"
        if path.parts[-len(suffix.parts):] == suffix.parts:
            roots.add(str(path.parents[len(rel.parts)]))
    return frozenset(roots)


def _legacy_owner_roots(rows: list[aiosqlite.Row]) -> dict[str, frozenset[str]]:
    return {
        task_id: _legacy_roots(records)
        for task_id, records in groupby(rows, key=lambda r: r[0])
    }


@dataclass
class OutputVersion:
    """同连接写入和其他连接提交分别计数。只供单次清理批次核对。"""

    connection: aiosqlite.Connection
    data_version: int
    changes: int


@dataclass(frozen=True)
class OutputOwner:
    """内存任务和未加载任务共用的归属快照。旧库的空集合表示只有登记路径。"""

    task_id: str
    output_dir: str
    created_at: str
    output_root: str | None
    legacy_roots: frozenset[str] | None = None
    status: str = ""
    claimed: bool = True

    @property
    def expected_root(self) -> str | None:
        if self.legacy_roots is None:
            return self.output_root
        if not self.legacy_roots:
            return os.path.abspath(self.output_dir)
        if len(self.legacy_roots) == 1:
            return next(iter(self.legacy_roots))
        return None


@dataclass
class TaskRow:
    """从 DB 读取的任务行（纯数据，不含运行时状态）"""

    task_id: str
    status: str
    image_dir: str
    output_dir: str
    llm: LLMConfig | None
    ocr: OCRConfig | None
    pii: PIIConfig | None
    code: CodeRestoreConfig | None
    error: str | None
    created_at: str
    updated_at: str
    #: PPT 模式配置快照。兼容旧行不传该字段。
    ppt: PowerPointRestoreConfig | None = None
    output_superseded: bool = False
    excluded_outputs: set[str] = field(default_factory=set)
    output_claimed: bool = True
    published_reports: set[str] | None = None
    output_root: str | None = None
    legacy_roots: frozenset[str] | None = None
    schedule: Schedule | None = None
    legacy_units: int = 0


@dataclass
class ResultRow:
    """从 DB 读取的结果行"""

    task_id: str
    output_path: str
    doc_title: str
    doc_dir: str
    error: str
    #: 旧行缺省为空。None 仅表示警告记录损坏，无法判定本册交付限制。
    warnings: list[PipelineWarning] | None = field(default_factory=list)
    preview_pages: dict[str, str] | None = None
    page_keys: set[str] | None = None

    @classmethod
    def from_row(cls, row: Sequence[Any]) -> ResultRow:
        """单项回查和批量加载共用告警、预览和页标验证。"""
        return cls(
            task_id=row[0], output_path=row[1], doc_title=row[2], doc_dir=row[3],
            error=row[4] or "", warnings=_parse_warnings_json(row[5]),
            preview_pages=_parse_preview_pages(row[6]),
            page_keys=_parse_page_keys(row[7]),
        )


@dataclass
class TaskHistory:
    """只在单批内持有原始登记。锁外逐任务解码，坏记录不影响同批其他任务。"""

    record: aiosqlite.Row
    encoding: str
    exclusions: set[bytes]
    results: list[aiosqlite.Row] = field(default_factory=list)

    @property
    def task_id(self) -> str:
        return bytes(self.record[0]).decode(self.encoding)

    def decode(self) -> tuple[TaskRow, list[ResultRow]]:
        """少读分册不能按零分册旧记录解释，少读撤销也不能开放交付。"""
        if len(self.results) != self.record[_RESULT_COUNT]:
            raise ValueError("历史分册与登记条数不符")
        task = TaskDatabase._row_to_task(self.record, self.encoding, self.exclusions)
        results = [ResultRow.from_row(_decoded(r, self.encoding)) for r in self.results]
        if task.output_claimed and task.output_root is None:
            task.legacy_roots = _legacy_roots(
                (r.output_path, r.doc_dir) for r in results
            )
        return task, results


@dataclass
class TaskListItem:
    """列表查询返回的精简任务信息"""

    task_id: str
    status: str
    image_dir: str
    output_dir: str
    error: str | None
    created_at: str
    result_count: int


@dataclass
class TaskListResult:
    """分页列表查询结果"""

    tasks: list[TaskListItem]
    total: int
    page: int
    page_size: int


def _parse_preview_pages(raw: str | None) -> dict[str, str] | None:
    """仅历史记录兼容空值，损坏的登记不能回退到当前渲染版本。"""
    if raw is None:
        return None
    try:
        return _PREVIEW_PAGES.validate_json(raw, strict=True)
    except ValueError:
        logger.warning("预览页摘要记录损坏，已停用此分册的派生页预览")
        return {}


def _parse_page_keys(raw: str | None) -> set[str] | None:
    """旧任务无名单。损坏的名单不能退回按正文猜测页标。"""
    if raw is None:
        return None
    try:
        return _PAGE_KEYS.validate_json(raw, strict=True)
    except ValueError:
        logger.warning("页标登记损坏，已停用此分册的页标定位")
        return set()


def _parse_warnings_json(raw: object) -> list[PipelineWarning] | None:
    """兼容旧任务裸中文串。解析失败不能抹去交付限制，日志不含警告原文。"""
    if raw is None:
        return []
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else None
        if not isinstance(parsed, list):
            raise ValueError
    except (ValueError, RecursionError):
        logger.warning("task_results.warnings 解析失败，已停止交付该册")
        return None
    return [PipelineWarning.from_json_item(item) for item in parsed]


class TaskDatabase:
    """SQLite 异步任务持久化"""

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._db: aiosqlite.Connection | None = None
        # 协程共享一个连接。WAL 不能隔离同一连接内的读写，读者也要等完整写事务
        # 提交或回滚，否则会缓存即将撤销的归属和结果。启动期初始化独占连接。
        self._write_lock = asyncio.Lock()

    @asynccontextmanager
    async def _write_txn(self) -> AsyncIterator[aiosqlite.Connection]:
        """统一写事务边界：锁内执行 → 正常收尾 commit；任何异常/取消 → rollback 重抛。

        共享单连接（#41）下，``execute`` 与 ``commit`` 之间发生异常或协程被 cancel
        时若不回滚，未提交的半开事务会残留在连接上，被下一个无关写者的 ``commit()``
        连带提交，破坏本方法声称的原子性（database.py 曾全文件零 rollback）。这里
        用 ``except BaseException`` 兜住普通异常与 ``CancelledError`` 两条路径统一
        回滚。

        取消路径为尽力而为：aiosqlite 在工作线程串行执行入队语句，回滚会排在已入队
        的写之后生效；但若 ``await db.rollback()`` 自身再次被取消则无法保证落地，
        故仅 ``suppress(Exception)`` 不吞二次 ``CancelledError``。异常路径（磁盘满 /
        IO 错 / 外键失败）则被完整覆盖。
        """
        db = self._get_db()
        async with self._write_lock:
            try:
                yield db
                await db.commit()
            except BaseException:
                with contextlib.suppress(Exception):
                    await db.rollback()
                raise

    async def initialize(self) -> None:
        """打开连接、建表、恢复中断任务。"""
        # 确保目录存在
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)

        self._db = await aiosqlite.connect(self._db_path)
        # CAST(TEXT AS BLOB) 沿用数据库编码，不能对已有 UTF-16 库猜测为 UTF-8。
        encoding, = await self._db.execute_fetchall("PRAGMA encoding")
        self._encoding: str = encoding[0]
        # 启用外键约束和 WAL 模式
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.execute("PRAGMA foreign_keys=ON")

        await self._db.execute(_CREATE_TASKS)
        await self._db.execute(_CREATE_TASKS_IDX_STATUS)
        await self._db.execute(_CREATE_TASKS_IDX_CREATED)
        # 两个新索引均覆盖旧前缀。先建后删，升级中断可重复执行。
        await self._db.execute("DROP INDEX IF EXISTS idx_tasks_status")
        await self._db.execute("DROP INDEX IF EXISTS idx_tasks_created")
        await self._db.execute(_CREATE_RESULTS)
        await self._db.execute(_CREATE_RESULTS_IDX)
        await self._db.execute(_CREATE_EXCLUSIONS)

        for col in ("llm", "ocr", "pii", "code", "ppt", "schedule"):
            await self._migrate_add_column("tasks", col, "TEXT")
        await self._migrate_add_column(
            "tasks", "output_superseded", "INTEGER NOT NULL DEFAULT 0",
        )
        await self._migrate_add_column(
            "tasks", "output_claimed", "INTEGER NOT NULL DEFAULT 1",
        )
        await self._migrate_add_column("tasks", "published_reports", "TEXT")
        await self._migrate_add_column("tasks", "output_root", "TEXT")
        await self._migrate_add_column(
            "task_results", "error", "TEXT NOT NULL DEFAULT ''",
        )
        # #96：每文档软降级（VL 退本地 / PDF 缺页等）留痕，JSON 数组字符串。
        await self._migrate_add_column(
            "task_results", "warnings", "TEXT NOT NULL DEFAULT '[]'",
        )
        await self._migrate_add_column("task_results", "preview_pages", "TEXT")
        await self._migrate_add_column("task_results", "page_keys", "TEXT")

        await self._db.commit()

        # 清洗历史明文 api_key（#37）：旧版曾把含 key 的 LLMConfig 整体入库。
        await self._scrub_persisted_api_keys()

        # 将中断的任务标记为失败
        await self._recover_interrupted()

    async def _migrate_add_column(
        self,
        table: str,
        column: str,
        col_type: str,
    ) -> None:
        """安全地为已有表添加新列（列已存在时跳过，其余失败上抛）。

        SQLite 的 ALTER TABLE 不支持 IF NOT EXISTS，靠捕获 "duplicate column
        name" 这一预期错误实现幂等；磁盘满/库锁/语法错等真实失败必须暴露，
        不能像旧版 suppress(Exception) 那样连真故障一起静默吞掉。
        """
        db = self._get_db()
        try:
            await db.execute(
                f"ALTER TABLE {table} ADD COLUMN {column} {col_type}"  # noqa: S608
            )
        except sqlite3.OperationalError as exc:
            if "duplicate column name" not in str(exc).lower():
                logger.error("迁移加列失败 %s.%s: %s", table, column, exc)
                raise
            logger.debug("列已存在，跳过迁移 %s.%s", table, column)

    async def close(self) -> None:
        """关闭数据库连接。"""
        if self._db is not None:
            await self._db.close()
            self._db = None

    # ── 写操作 ──────────────────────────────────────────

    async def insert_task(
        self,
        task_id: str,
        status: str,
        image_dir: str,
        output_dir: str,
        llm: LLMConfig | None = None,
        ocr: OCRConfig | None = None,
        pii: PIIConfig | None = None,
        code: CodeRestoreConfig | None = None,
        ppt: PowerPointRestoreConfig | None = None,
        created_at: str | None = None,
        output_claimed: bool = True,
        output_root: str | None = None,
        schedule: Schedule | None = None,
    ) -> None:
        """插入新任务。llm/ocr/pii/code/ppt 为完整 Config 快照。"""
        now = created_at or datetime.now().isoformat()
        params = (
            task_id,
            status,
            image_dir,
            output_dir,
            # api_key 绝不落库（#37）：明文持久化 = 长期凭据泄漏面（备份/
            # 快照/误传 DB 均带 key）。resume/水合时由
            # llm.credentials.refill_api_key_from_env 从环境补回。其余
            # Config 当前无凭据字段（config.py 审计：唯一凭据即 llm.api_key）。
            (
                llm.model_dump_json(exclude={"api_key"})
                if llm is not None
                else None
            ),
            ocr.model_dump_json() if ocr is not None else None,
            pii.model_dump_json() if pii is not None else None,
            code.model_dump_json() if code is not None else None,
            ppt.model_dump_json() if ppt is not None else None,
            now,
            now,
            int(output_claimed),
            output_root,
            schedule.model_dump_json() if schedule is not None else None,
        )
        async with self._write_txn() as db:
            await db.execute(
                """\
                INSERT INTO tasks
                    (task_id, status, image_dir, output_dir,
                     llm, ocr, pii, code, ppt,
                     created_at, updated_at, output_claimed, output_root, schedule)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                params,
            )

    async def resolve_schedule(
        self, task_id: str, created: str, registered: Schedule, resolved: Schedule,
    ) -> None:
        """只允许同一处理中的任务确认一次。登记变化时不得覆盖新持有者的目标。"""
        if (registered.units is not None or resolved.units is None
                or resolved != registered.resolve(resolved.units)):
            raise ValueError("任务调度目标不匹配")
        async with self._write_txn() as db:
            async with db.execute(
                "UPDATE tasks SET schedule=? WHERE task_id=? AND created_at=? "
                "AND status=? AND schedule=?",
                (resolved.model_dump_json(), task_id, created, "processing",
                 registered.model_dump_json()),
            ) as cursor:
                if cursor.rowcount != 1:
                    raise ValueError("任务调度登记发生变化")

    async def update_status(
        self,
        task_id: str,
        status: str,
        error: str | None = None,
        *, published_reports: set[str] | None = None,
    ) -> None:
        """更新任务状态。"""
        now = datetime.now().isoformat()
        async with self._write_txn() as db:
            cursor = await db.execute(
                "UPDATE tasks SET status=?, error=?, updated_at=?, "
                "published_reports=COALESCE(?,published_reports) "
                "WHERE task_id=?",
                (status, error, now, _reports_json(published_reports), task_id),
            )
            if cursor.rowcount == 0:
                # 目标行缺失（新任务 INSERT 曾失败 / task_id 串档）→ UPDATE 静默 no-op
                # 会丢掉状态变更。不再静默：留痕告警让持久化断裂可见（#25）。
                logger.warning(
                    "update_status 未命中任何行：任务 %s 在 DB 中不存在"
                    "（新任务持久化失败？），状态更新 status=%s 未落库",
                    task_id, status,
                )

    async def insert_results(
        self,
        task_id: str,
        results: Sequence[_ResultInput],
    ) -> None:
        """批量插入任务结果。

        参数:
            results: [(output_path, doc_title, doc_dir, error), ...]
                兼容旧调用方的三元组，缺省 error 视为空串。
        """
        normalized = self._normalize_results(results)
        async with self._write_txn() as db:
            await db.executemany(_INSERT_RESULT, [(task_id, *r) for r in normalized])

    @staticmethod
    def _normalize_results(results: Sequence[_ResultInput]) -> list[_ResultValues]:
        """为历史调用补齐错误、告警及可空的预览和页标登记。"""
        normalized: list[_ResultValues] = []
        for row in results:
            if len(row) == 3:
                normalized.append((*row, "", "[]", None, None))
            elif len(row) == 4:
                normalized.append((*row, "[]", None, None))
            elif len(row) == 5:
                normalized.append((*row, None, None))
            elif len(row) == 6:
                normalized.append((*row, None))
            else:
                normalized.append(row)
        return normalized

    async def complete_task_with_results(
        self,
        task_id: str,
        status: str,
        results: Sequence[_ResultInput],
        error: str | None = None,
        *, published_reports: set[str] | None = None,
    ) -> None:
        """原子写入终态：单事务内 UPDATE 状态 + 批量 INSERT 结果，一次 commit。

        避免 update_status / insert_results 两次独立 commit 之间崩溃 →
        tasks 行已是终态但 task_results 为空、且 _recover_interrupted 只修
        pending/processing 无法补救（"完成但零结果"不可恢复下载）。
        """
        now = datetime.now().isoformat()
        normalized = self._normalize_results(results)
        async with self._write_txn() as db:
            cursor = await db.execute(
                "UPDATE tasks SET status=?, error=?, updated_at=?, "
                "published_reports=COALESCE(?,published_reports) "
                "WHERE task_id=?",
                (status, error, now, _reports_json(published_reports), task_id),
            )
            if cursor.rowcount == 0:
                # 终态 UPDATE 未命中任务行：新任务 INSERT 曾失败 → 结果 INSERT 随后
                # 会因外键失败（PRAGMA foreign_keys=ON），此处先留痕，避免"终态与结果
                # 静默丢失"（#25）。不 raise：让下方 INSERT 的外键错误按 _write_txn
                # 回滚 + 重抛，交由调用方 _persist_results 记录（#18）。
                logger.warning(
                    "complete_task_with_results 未命中任务行：任务 %s 在 DB 中不存在"
                    "（新任务持久化失败？），终态 status=%s 与结果将无法落库",
                    task_id, status,
                )
            if normalized:
                await db.executemany(
                    _INSERT_RESULT, [(task_id, *r) for r in normalized],
                )

    @staticmethod
    async def _exclude_outputs(
        db: aiosqlite.Connection, superseded: tuple[str, ...],
        nested: tuple[tuple[str, str], ...],
    ) -> None:
        if superseded:
            await db.executemany(
                "UPDATE tasks SET output_superseded=1 WHERE task_id=?",
                [(other,) for other in superseded],
            )
        if nested:
            await db.executemany(
                """INSERT INTO task_output_exclusions(task_id,prefix)
                   VALUES (?,?) ON CONFLICT(task_id,prefix) DO NOTHING""", nested,
            )

    async def claim_output(
        self, task_id: str, output_dir: str, superseded: tuple[str, ...],
        nested: tuple[tuple[str, str], ...],
        *, output_root: str | None = None,
        check_active: Callable[[], None] | None = None,
    ) -> None:
        """在同一事务确认后继已登记并撤销被覆盖的旧归属。"""
        async with self._write_txn() as db:
            if check_active is not None:
                check_active()
            cursor = await db.execute(
                """UPDATE tasks SET status='processing', updated_at=?, output_claimed=1,
                published_reports='[]'
                WHERE task_id=? AND output_dir=? AND output_root IS ?
                AND output_superseded=0
                AND status IN ('pending','processing') AND output_claimed=0
                AND NOT EXISTS (
                    SELECT 1 FROM task_output_exclusions WHERE task_id=?
                )""",
                (datetime.now().isoformat(), task_id, output_dir, output_root, task_id),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("无法确认任务输出登记")
            await self._exclude_outputs(db, superseded, nested)
            if check_active is not None:
                check_active()

    async def confirm_legacy_root(
        self, task_id: str, output_dir: str, root: str,
    ) -> bool:
        """回收旧版零分册目录前记录已核实的落点，供删除记录失败后重试。"""
        async with self._write_txn() as db:
            cursor = await db.execute(
                """UPDATE tasks SET output_root=?
                   WHERE task_id=? AND output_dir=? AND output_root IS NULL
                   AND output_claimed=1 AND status IN ('completed','failed')
                   AND NOT EXISTS (SELECT 1 FROM task_results WHERE task_id=?)""",
                (root, task_id, output_dir, task_id),
            )
            return cursor.rowcount == 1

    async def delete_task(
        self, task_id: str, *, superseded: tuple[str, ...] = (),
        nested: tuple[tuple[str, str], ...] = (),
        version: OutputVersion | None = None,
    ) -> bool:
        """与删除同一事务撤销旧任务对复用输出的归属，不因后继消失重新开放。"""
        async with self._write_txn() as db:
            before = db.total_changes
            await self._exclude_outputs(db, superseded, nested)
            cursor = await db.execute(
                "DELETE FROM tasks WHERE task_id=?", (task_id,)
            )
            after = db.total_changes
        # 仅在成功提交且之前没有插入其他写入时，认领本次删除和外键级联的变化。
        if version and version.connection is db and version.changes == before:
            version.changes = after
        return cursor.rowcount > 0

    # ── 读操作 ──────────────────────────────────────────

    async def output_version(self) -> OutputVersion:
        """data_version 不统计同一连接自己的提交，必须同时比对 total_changes。"""
        async with self._write_lock:
            db = self._get_db()
            row, = await db.execute_fetchall("PRAGMA data_version")
            return OutputVersion(db, row[0], db.total_changes)

    async def output_owners(
        self, known: Collection[str] = (), *, include_unclaimed: bool = False,
    ) -> list[OutputOwner]:
        """默认只补查已认领者。批量清理同时核对未认领任务的登记和状态。"""
        db = self._get_db()
        query = "SELECT task_id, output_dir, created_at, output_root"
        if include_unclaimed:
            query += """, status, CASE WHEN output_claimed IN (0,1)
                         THEN output_claimed END FROM tasks"""
        else:
            # 只有明确的 0 能排除持有人。坏标记不允许接手删除，也不能让旁人误删。
            query += ", '', 1 FROM tasks WHERE output_claimed IS NOT 0"
        paths: list[aiosqlite.Row] = []
        async with self._write_lock:
            async with db.execute(query) as cursor:
                rows = [r for r in await cursor.fetchall() if r[0] not in known]
            if include_unclaimed and any(r[5] is None for r in rows):
                raise ValueError("归属标记损坏，须逐项核对")
            legacy = [r[0] for r in rows if r[3] is None and r[5]]
            for start in range(0, len(legacy), 500):
                batch = legacy[start:start + 500]
                marks = ",".join("?" for _ in batch)
                sql = f"""SELECT task_id, output_path, doc_dir FROM task_results
                          WHERE task_id IN ({marks})
                          ORDER BY task_id"""  # noqa: S608
                async with db.execute(sql, batch) as cursor:
                    paths.extend(await cursor.fetchall())
        roots = await asyncio.to_thread(_legacy_owner_roots, paths) if paths else {}
        return [
            OutputOwner(
                r[0], r[1], _owner_time(r[2]) if include_unclaimed else r[2], r[3],
                roots.get(r[0], frozenset()) if r[3] is None and r[5] else None,
                r[4], bool(r[5]),
            )
            for r in rows
        ]

    async def get_task(self, task_id: str) -> TaskRow | None:
        """查询单个任务。"""
        db = self._get_db()
        query = f"""SELECT {_TASK_FIELDS},
                    CASE WHEN t.schedule IS NULL THEN {_UNIT_COUNT} ELSE 0 END
                    FROM tasks t WHERE task_id=?"""  # noqa: S608
        async with self._write_lock:
            async with db.execute(query, (task_id,)) as cursor:
                row = await cursor.fetchone()
            if row is None:
                return None
            excluded = await _read_exclusions(db, [row])
            legacy: Iterable[aiosqlite.Row] = ()
            if row[13] and row[15] is None:
                paths = "SELECT output_path, doc_dir FROM task_results WHERE task_id=?"
                async with db.execute(paths, (task_id,)) as cursor:
                    legacy = await cursor.fetchall()
        task = self._row_to_task(row, self._encoding, excluded[row[0]])
        if task.output_claimed and task.output_root is None:
            task.legacy_roots = _legacy_roots(legacy)
        return task

    async def get_results(self, task_id: str) -> list[ResultRow]:
        """查询任务的所有结果。"""
        db = self._get_db()
        query = f"""SELECT {_RESULT_FIELDS} FROM task_results
                    WHERE task_id=? ORDER BY id"""  # noqa: S608
        async with self._write_lock:
            rows = await db.execute_fetchall(query, (task_id,))
        return [ResultRow.from_row(_decoded(r, self._encoding)) for r in rows]

    async def history_batch(
        self, before: tuple[bytes, bytes] | None, limit: int,
    ) -> tuple[list[TaskHistory], tuple[bytes, bytes] | None, bool]:
        """返回本批、下一批游标和是否发现非法排序键。多取一条判断末批。"""
        db = self._get_db()
        size = max(1, min(limit, 500))
        where = (
            f"(created_at, task_id) < ({_HISTORY_TEXT_KEY}, {_HISTORY_TEXT_KEY})"
            if before else ""
        )
        # 普通 TEXT 主键允许 NULL，它与同秒游标比较不会命中。首批沿主键索引检查一次。
        nulls = "0" if before else "EXISTS(SELECT 1 FROM tasks WHERE task_id IS NULL)"
        query = f"""SELECT {_TASK_FIELDS}, {_UNIT_COUNT}, {_TEXT_ORDER}, {nulls}
                    FROM tasks t"""  # noqa: S608
        order = " ORDER BY created_at DESC, task_id DESC LIMIT ?"
        params = (*(before or ()), size + 1)
        async with self._write_lock:
            sql = query + (" WHERE " + where if where else "") + order
            rows = list(await db.execute_fetchall(sql, params))
            # BLOB 与同字节 TEXT 可共存。预读行也要检查，异常批次重新选取文本键。
            invalid = any(not row[_VALID_ORDER] for row in rows)
            damaged = invalid or bool(rows and rows[0][_HAS_NULL])
            if invalid:
                valid = _TEXT_ORDER + (" AND " + where if where else "")
                sql = query + " WHERE " + valid + order
                rows = list(await db.execute_fetchall(sql, params))
            if not rows:
                return [], None, damaged
            more = (rows[size - 1][9], rows[size - 1][0]) if len(rows) > size else None
            rows = rows[:size]
            excluded = await _read_exclusions(db, rows)
            batch = {
                row[0]: TaskHistory(row, self._encoding, excluded[row[0]])
                for row in rows
            }
            ids = tuple(batch)
            marks = ",".join(_HISTORY_TEXT_KEY for _ in ids)
            results = f"""SELECT {_RESULT_FIELDS} FROM task_results
                          WHERE task_id IN ({marks})
                          ORDER BY task_id, id"""  # noqa: S608
            registered = await db.execute_fetchall(results, ids)
        for result in registered:
            batch[result[0]].results.append(result)
        return list(batch.values()), more, damaged

    async def _read_keys(self, sql: str, params: Sequence[str] = ()) -> set[str]:
        """在一个读取窗口内分批收齐唯一值。查询中断时不返回部分结果。"""
        db = self._get_db()
        keys: set[str] = set()
        async with self._write_lock, db.execute(sql, params) as cursor:
            while batch := await cursor.fetchmany(500):
                keys.update(row[0] for row in batch)
        return keys

    async def referenced_image_dirs(self) -> set[str]:
        """所有状态都可能持有输入，包含旧库中无法解码的任务。"""
        return await self._read_keys(
            "SELECT image_dir FROM tasks WHERE image_dir != ''",
        )

    async def cleanup_task_ids(self, statuses: Collection[str]) -> set[str]:
        """只投影终态任务 ID，不查分册与总数。"""
        selected = sorted({"completed", "failed"}.intersection(statuses))
        if not selected:
            return set()
        marks = ",".join("?" for _ in selected)
        return await self._read_keys(
            f"SELECT task_id FROM tasks WHERE status IN ({marks})", selected,  # noqa: S608
        )

    async def cleanup_rows(self, keys: list[str]) -> dict[str, TaskRow | None]:
        """只供已取得归属快照的删除操作。登记或前缀损坏时仅保留该项。"""
        if not 1 <= len(keys) <= 200:
            raise ValueError("清理登记须分批读取")
        marks = ",".join("?" for _ in keys)
        sql = f"""SELECT {_TASK_FIELDS} FROM tasks t
                  WHERE task_id IN ({marks})"""  # noqa: S608
        async with self._write_lock:
            db = self._get_db()
            rows = list(await db.execute_fetchall(sql, keys))
            excluded = await _read_exclusions(db, rows)
        result: dict[str, TaskRow | None] = {}
        for row in rows:
            key = row[0].decode(self._encoding)
            try:
                result[key] = self._row_to_task(row, self._encoding, excluded[row[0]])
            except (ValueError, TypeError, RecursionError) as exc:
                logger.warning(
                    "清理登记解码失败，任务 %s，错误类型 %s", key, type(exc).__name__,
                )
                result[key] = None
        return result

    async def list_tasks(
        self,
        status: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> TaskListResult:
        """分页查询任务列表（按创建时间倒序）。"""
        db = self._get_db()

        # 构建 WHERE 子句
        where = ""
        params: list[str | int] = []
        if status is not None:
            where = "WHERE t.status = ?"
            params.append(status)

        # 总数
        count_sql = f"SELECT COUNT(*) FROM tasks t {where}"  # noqa: S608

        # 先沿联合索引截取目标页，只在本页对 idx_results_task 做覆盖计数。
        offset = (page - 1) * page_size
        query = f"""\
            SELECT t.task_id, t.status, t.image_dir, t.output_dir,
                   t.error, t.created_at,
                   (SELECT COUNT(*) FROM task_results r
                    WHERE r.task_id = t.task_id) AS result_count
            FROM tasks t
            {where}
            ORDER BY t.created_at DESC, t.task_id DESC
            LIMIT ? OFFSET ?"""  # noqa: S608
        async with self._write_lock:
            count, = await db.execute_fetchall(count_sql, params)
            total: int = count[0]
            rows = await db.execute_fetchall(query, [*params, page_size, offset])

        items = [
            TaskListItem(
                task_id=r[0],
                status=r[1],
                image_dir=r[2],
                output_dir=r[3],
                error=r[4],
                created_at=r[5],
                result_count=r[6],
            )
            for r in rows
        ]

        return TaskListResult(
            tasks=items,
            total=total,
            page=page,
            page_size=page_size,
        )

    # ── 内部方法 ────────────────────────────────────────

    def _get_db(self) -> aiosqlite.Connection:
        """获取数据库连接，未初始化时报错。"""
        if self._db is None:
            msg = "数据库未初始化，请先调用 initialize()"
            raise RuntimeError(msg)
        return self._db

    async def _recover_interrupted(self) -> None:
        """将中断的 pending/processing 任务标记为 failed。"""
        db = self._get_db()
        now = datetime.now().isoformat()
        cursor = await db.execute(
            """\
            UPDATE tasks
            SET status='failed', error='服务重启中断', updated_at=?
            WHERE status IN ('pending', 'processing')""",
            (now,),
        )
        if cursor.rowcount > 0:
            logger.info("已将 %d 个中断任务标记为失败", cursor.rowcount)
        await db.commit()

    async def _scrub_persisted_api_keys(self) -> None:
        """清洗历史明文 ``api_key``（#37）：抹掉已落库 ``tasks.llm`` 内的 key。

        旧版本曾把含明文 ``api_key`` 的 ``LLMConfig`` 整体序列化入库，旧记录及
        其备份/快照长期留存凭据。启动时一次性把 key 字段从 JSON 中移除（与新写
        入的 ``exclude={"api_key"}`` 格式一致）。幂等：已无 key 的行不重写；JSON
        损坏的行跳过并记 warning（``_row_to_task`` 无 try/except 容错分支，旧说法
        有误；若损坏原文残留 ``api_key`` 子串则单独告警，提示可能仍留明文凭据）。
        """
        db = self._get_db()
        scrubbed = skipped = 0
        after: int | None = None
        while True:
            # 写回前耗尽并关闭该批读取，避免在同一连接上修改仍在扫描的表。
            sql = ("SELECT rowid, CAST(llm AS BLOB) FROM tasks "
                   "WHERE llm IS NOT NULL AND llm != ''")
            if after is not None:
                sql += " AND rowid > ?"
            rows = list(await db.execute_fetchall(
                sql + " ORDER BY rowid LIMIT 500", () if after is None else (after,),
            ))
            if not rows:
                break
            updates, damaged = _clean_configs(rows, self._encoding)
            skipped += damaged
            if updates:
                await db.executemany("UPDATE tasks SET llm=? WHERE rowid=?", updates)
                scrubbed += len(updates)
            if len(rows) < 500:
                break
            after = rows[-1][0]
        if scrubbed:
            logger.info("已清洗 %d 条历史任务的明文 api_key（#37）", scrubbed)
            await db.commit()
        if skipped:
            logger.warning(
                "scrub: %d 行 tasks.llm JSON 损坏被跳过未清洗", skipped,
            )

    @staticmethod
    def _row_to_task(
        record: aiosqlite.Row, encoding: str, exclusions: set[bytes],
    ) -> TaskRow:
        """历史加载、详情和清理共用登记校验。错型前缀不能在过滤后静默消失。"""
        if len(exclusions) != record[_EXCLUDED]:
            raise ValueError("任务失效前缀与登记条数不符")
        row = _decoded(record, encoding)
        llm_raw = row[4]
        ocr_raw = row[5]
        pii_raw = row[6]
        code_raw = row[7]
        ppt_raw = row[11]
        return TaskRow(
            task_id=row[0],
            status=row[1],
            image_dir=row[2],
            output_dir=row[3],
            llm=LLMConfig.model_validate_json(llm_raw) if llm_raw else None,
            ocr=OCRConfig.model_validate_json(ocr_raw) if ocr_raw else None,
            pii=PIIConfig.model_validate_json(pii_raw) if pii_raw else None,
            code=(
                CodeRestoreConfig.model_validate_json(code_raw)
                if code_raw else None
            ),
            ppt=(
                PowerPointRestoreConfig.model_validate_json(ppt_raw)
                if ppt_raw else None
            ),
            error=row[8],
            created_at=row[9],
            updated_at=row[10],
            output_superseded=bool(row[12]),
            excluded_outputs={prefix.decode(encoding) for prefix in exclusions},
            output_claimed=bool(row[13]),
            published_reports=(
                _REPORTS.validate_json(row[14], strict=True)
                if row[14] is not None else None
            ),
            output_root=row[15],
            schedule=(
                Schedule.model_validate_json(row[16]) if row[16] is not None else None
            ),
            legacy_units=(
                row[_RESULT_COUNT]
                if row[16] is None and len(row) > _RESULT_COUNT else 0
            ),
        )


def _reports_json(paths: set[str] | None) -> str | None:
    """空清单表示本轮未发布任何报告，保留 NULL 仅供历史记录兼容。"""
    return json.dumps(sorted(paths), ensure_ascii=False) if paths is not None else None
