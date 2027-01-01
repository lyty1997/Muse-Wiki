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

"""LLM 精修结果的磁盘缓存 — 让失败任务 resume 时跳过已完成的 LLM 调用。

设计要点
========
- **内容寻址**：key = sha256(model | api_base | prompt 字面量 | 输入文本)，
  分段另核对序号、总段数和重叠行数，配置变更（换模型、换 prompt）自然 miss。
- **只缓存成功结果**：`truncated=True` 或 refine 抛异常时不 put，下次 resume
  给它再一次机会。截断的结果若写进缓存，会让后续所有续跑永远用半截输出。
- **段级 + 整文档级两套**：prompt 不同、用途不同，各自独立命名空间。
- **文件布局**：`{output_dir}/.llm_cache/{kind}_{sha}.json`；JSON 序列化便于
  人工排查，单段一个文件避免并发写冲突。

与 OCR 缓存的对比
================
OCR 层：`{stem}_OCR/result.mmd` 存在即 load，按 image stem 粒度。
LLM 层：保留原地址，以便私有续跑仍能核实同源回复。旧边界不能证明时只作复核证据。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import stat
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from docrestore.models import Gap, RefinedResult
from docrestore.privacy.aliases import active_aliases

logger = logging.getLogger(__name__)

# 段级 / PPT 按页 / 整文档级各自独立命名空间，避免 prompt 模板不同时误命中
# （slide 用 SLIDE_REFINE_SYSTEM_PROMPT，与文档分段 prompt 不同，不能共用 key）
_KIND_SEGMENT = "seg"
_KIND_SLIDE = "slide"
_KIND_FINAL = "final"


class _Cut(BaseModel):
    """分册内的切点提示。其值不具有授权、缓存命中或执行样本语义。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    chars: int = Field(gt=0)


@dataclass
class SegmentUse:
    """本次查找的合同。一次调用内返回兼容性，不在共享缓存实例上存最近查询状态。"""

    boundary: tuple[int, int, int]
    review: bool
    compatible: bool = False


@dataclass(repr=False)
class _DocumentReview:
    """任务内按键保留旧命中。变更为 None 表示删除，其他值是已编码的替换内容。"""

    hits: set[Path] = field(default_factory=set)
    changes: dict[Path, dict[str, object] | None] = field(default_factory=dict)


class LLMCache:
    """LLM 精修结果磁盘缓存。

    线程/协程安全性：pipeline 当前串行调用 refine，无并发写同一 key 的场景；
    异常仅记 warning，不阻断主流程。
    """

    def __init__(
        self, cache_dir: Path, *, enabled: bool = True, private: bool = False,
        defer_discards: bool = False,
    ) -> None:
        self._dir = cache_dir
        self._enabled = enabled
        self._private = private
        self._used_segment_paths: set[Path] = set()
        # 用新内容覆盖同一键也会丢掉原记录，和删除遵守同一文档复核边界。
        self._review = _DocumentReview() if defer_discards else None
        if enabled:
            # 提前建目录而不是 lazy，方便权限问题早暴露
            try:
                if private:
                    # 根和配置子目录均限制为当前用户，不能跟随旧目录软链。
                    for directory in (self._dir.parent, self._dir):
                        if directory.is_symlink():
                            raise ValueError("脱敏缓存目录不能是符号链接")
                        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                        state = directory.stat()
                        if state.st_uid != os.getuid() or state.st_mode & 0o077:
                            raise ValueError("脱敏缓存目录的所有者或权限无效")
                else:
                    self._dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                self._warn("目录创建失败，降级为无缓存", self._dir, exc)
                self._enabled = False

    def _warn(self, reason: str, path: Path, exc: Exception | None = None) -> None:
        """私有任务的缓存日志不包含目录名或异常可能回显的用户内容。"""
        if self._private:
            logger.warning("LLM 脱敏缓存%s", reason)
        else:
            logger.warning("LLM 缓存%s: %s (%s)", reason, path, exc)

    @property
    def enabled(self) -> bool:
        return self._enabled

    def pin_target(
        self, *, model: str, api_base: str, anchor: str, suggested: int,
        minimum: int, maximum: int,
    ) -> int:
        """只在本册普通缓存内回放切段目标。无效时重估，不能覆盖本轮硬上限。"""
        if not self.enabled or self._private or self._review is not None:
            return suggested
        key = self._make_key(
            _KIND_SEGMENT, model=model, api_base=api_base, text=anchor,
        )
        path = self._path("cut", key)
        raw = self._read(path)
        if raw is not None:
            try:
                target = _Cut.model_validate_json(raw).chars
                if minimum <= target <= maximum:
                    return target
            except ValidationError:
                pass
            self._warn("切点提示无效，按本轮估计重建", path)
        if minimum <= suggested <= maximum:
            self._write(path, {"chars": suggested})
        return suggested

    def get_segment(
        self, *, model: str, api_base: str, text: str, slide: bool = False,
        use: SegmentUse | None = None,
    ) -> RefinedResult | None:
        """命中段级缓存返回 RefinedResult；miss 返回 None。

        ``slide=True``（PPT 按页精修）走独立 ``slide`` 命名空间，按 slide prompt
        指纹计算 key，与文档分段缓存互不串味。
        """
        kind = _KIND_SLIDE if slide else _KIND_SEGMENT
        return self._get(
            kind, model=model, api_base=api_base, text=text, use=use,
        )

    def put_segment(
        self,
        *,
        model: str,
        api_base: str,
        text: str,
        result: RefinedResult,
        slide: bool = False,
        boundary: tuple[int, int, int] = (0, 1, 0),
    ) -> None:
        """写段级缓存。`truncated=True` 直接跳过。``slide=True`` 走 slide 命名空间。"""
        kind = _KIND_SLIDE if slide else _KIND_SEGMENT
        self._put(
            kind,
            model=model, api_base=api_base, text=text, result=result, boundary=boundary,
        )

    def discard_used_segments(self) -> None:
        """只失效本实例实际读取或写入的段和幻灯片缓存，保留其他缓存。"""
        for path in self._used_segment_paths:
            self._discard_path(path)
        self._used_segment_paths.clear()

    def discard_segment(
        self, *, model: str, api_base: str, text: str, slide: bool = False,
    ) -> None:
        """失效本次复核未通过的文档段或幻灯片缓存。"""
        self._discard(_KIND_SLIDE if slide else _KIND_SEGMENT,
                      model=model, api_base=api_base, text=text)

    def discard_final(self, *, model: str, api_base: str, markdown: str) -> None:
        """失效本次复核未通过的整篇精修缓存。"""
        self._discard(_KIND_FINAL, model=model, api_base=api_base, text=markdown)

    def _discard(self, kind: str, *, model: str, api_base: str, text: str) -> None:
        if not self._enabled:
            return
        path = self._path(kind, self._make_key(kind, model=model, api_base=api_base,
                                               text=text))
        self._discard_path(path)
        self._used_segment_paths.discard(path)

    def _discard_path(self, path: Path) -> None:
        if self._review is not None:
            self._review.changes[path] = None
            return
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning("无法失效未通过来源核验的精修缓存")

    def finish_review(self, *, keep_context: bool) -> None:
        """整篇复核后才允许更改旧命中。中途退出或需要原链时不提交。"""
        review, self._review = self._review, None
        if review is None or keep_context:
            return
        for path, payload in review.changes.items():
            if payload is None:
                self._discard_path(path)
            else:
                self._write(path, payload)

    def get_final(
        self, *, model: str, api_base: str, markdown: str,
    ) -> RefinedResult | None:
        """命中整文档级缓存返回 RefinedResult；miss 返回 None。"""
        return self._get(
            _KIND_FINAL, model=model, api_base=api_base, text=markdown,
        )

    def put_final(
        self,
        *,
        model: str,
        api_base: str,
        markdown: str,
        result: RefinedResult,
    ) -> None:
        """写整文档级缓存。"""
        self._put(
            _KIND_FINAL,
            model=model, api_base=api_base, text=markdown, result=result,
        )

    # ── 内部 ──────────────────────────────────────────────

    def _path(self, kind: str, key: str) -> Path:
        return self._dir / f"{kind}_{key}.json"

    def _make_key(
        self, kind: str, *, model: str, api_base: str, text: str,
    ) -> str:
        """prompt 字面量 + model + api_base + 文本 → sha256 前 32 字符。

        prompt 字面量 import 在此处以避免循环依赖，且保证 prompt 文件修改
        自动触发 fingerprint 变化（Python 启动时一次性 hash）。
        """
        # 延迟 import：prompts.py 依赖 models.py，llm/__init__.py 不想拉满
        from docrestore.llm import prompts

        if kind == _KIND_SEGMENT:
            prompt_body = (
                prompts.REFINE_SYSTEM_PROMPT
                + "\n"
                + prompts.REFINE_USER_TEMPLATE
            )
        elif kind == _KIND_SLIDE:
            prompt_body = (
                prompts.SLIDE_REFINE_SYSTEM_PROMPT
                + "\n"
                + prompts.REFINE_USER_TEMPLATE
            )
        elif kind == _KIND_FINAL:
            prompt_body = (
                prompts.FINAL_REFINE_SYSTEM_PROMPT
                + "\n"
                + prompts.FINAL_REFINE_USER_TEMPLATE
            )
        else:
            # 防御：未来新增 kind 时显式失败好排查
            raise ValueError(f"未知缓存 kind: {kind}")

        h = hashlib.sha256()
        h.update(kind.encode("utf-8"))
        h.update(b"\0")
        h.update(model.encode("utf-8"))
        h.update(b"\0")
        h.update(api_base.encode("utf-8"))
        h.update(b"\0")
        h.update(prompt_body.encode("utf-8"))
        h.update(b"\0")
        aliases = active_aliases.get()
        if aliases is None:
            h.update(text.encode("utf-8"))
        else:
            # 摘要包含代号配置及文本/引用的类型，原文与生成的同形代号具有不同的键。
            h.update(b"\xffalias2\0")
            h.update(json.dumps([aliases.entries, aliases.pack(text)]).encode("utf-8"))
        # 32 字符足够防冲突（2^128），同时文件名不过长
        return h.hexdigest()[:32]

    def _read(self, path: Path) -> str | None:
        """只从安全打开并验证身份的普通文件读取缓存。"""
        nofollow = getattr(os, "O_NOFOLLOW", None)
        if self._private and nofollow is None:
            self._warn("无法安全读取，忽略缓存", path)
            return None
        try:
            # 不具备 O_NOFOLLOW 的平台保留非隐私缓存，但仍先后核对文件身份。
            previous = path.lstat() if nofollow is None else None
            if previous is not None and not stat.S_ISREG(previous.st_mode):
                self._warn("不是普通文件，忽略缓存", path)
                return None
            flags = os.O_RDONLY | (nofollow or 0) | getattr(os, "O_NONBLOCK", 0)
            fd = os.open(path, flags)
            try:
                file = os.fdopen(fd, encoding="utf-8")
            except BaseException:
                os.close(fd)
                raise
            with file:
                state = os.fstat(file.fileno())
                if (not stat.S_ISREG(state.st_mode)
                        or (previous is not None and (
                            state.st_dev, state.st_ino,
                        ) != (previous.st_dev, previous.st_ino))
                        or (self._private and (
                            state.st_uid != os.getuid() or state.st_mode & 0o077
                            or state.st_nlink != 1
                        ))):
                    self._warn("文件身份或权限无效，忽略缓存", path)
                    return None
                return file.read()
        except FileNotFoundError:
            return None
        except (OSError, UnicodeError) as exc:
            self._warn("读取失败（忽略）", path, exc)
            return None

    def _get(
        self,
        kind: str,
        *,
        model: str,
        api_base: str,
        text: str,
        use: SegmentUse | None = None,
    ) -> RefinedResult | None:
        if not self._enabled:
            return None
        key = self._make_key(
            kind, model=model, api_base=api_base, text=text,
        )
        path = self._path(kind, key)
        raw = self._read(path)
        if raw is None:
            return None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            self._warn("读取失败（忽略）", path, exc)
            return None

        try:
            if use is not None:
                stored = data.get("segment")
                use.compatible = (
                    stored == list(use.boundary) and all(type(n) is int for n in stored)
                )
                if not use.compatible and not use.review:
                    return None
            aliases = active_aliases.get()
            markdown = data["markdown"]
            gaps = data.get("gaps", [])
            if aliases is not None:
                markdown = aliases.unpack(markdown)
                gaps = [
                    {k: v if k == "filled" else aliases.unpack(v) for k, v in g.items()}
                    for g in gaps
                ]
            result = RefinedResult(
                markdown=markdown,
                gaps=[Gap(**g) for g in gaps],
                # 命中的都是 put 时未截断的（put 已过滤），这里稳妥取字段
                truncated=bool(data.get("truncated", False)),
            )
            if self._review is not None:
                self._review.hits.add(path)
            if kind in {_KIND_SEGMENT, _KIND_SLIDE}:
                self._used_segment_paths.add(path)
            return result
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            self._warn("格式不合法（忽略）", path, exc)
            return None

    def _put(
        self,
        kind: str,
        *,
        model: str,
        api_base: str,
        text: str,
        result: RefinedResult,
        boundary: tuple[int, int, int] | None = None,
    ) -> None:
        if not self._enabled:
            return
        # 核心不变式：截断的结果永远不写 — 否则 resume 会永久沿用半截输出
        if result.truncated:
            return
        key = self._make_key(
            kind, model=model, api_base=api_base, text=text,
        )
        path = self._path(kind, key)
        aliases = active_aliases.get()
        gaps = [asdict(g) for g in result.gaps]
        payload: dict[str, object] = {
            "markdown": aliases.pack(result.markdown) if aliases else result.markdown,
            "gaps": [
                {k: aliases.pack(v) if isinstance(v, str) else v for k, v in g.items()}
                for g in gaps
            ] if aliases else gaps,
            "truncated": result.truncated,
            "input_len": len(text),
        }
        if boundary is not None:
            payload["segment"] = list(boundary)
        review = self._review
        if review is not None and (path in review.hits or path in review.changes):
            # 在当前别名作用域内完成编码。新键照常落盘，保留中断续跑能力。
            review.changes[path] = payload
        elif not self._write(path, payload):
            return
        if kind in {_KIND_SEGMENT, _KIND_SLIDE}:
            self._used_segment_paths.add(path)

    def _write(self, path: Path, payload: dict[str, object]) -> bool:
        # 独占创建同目录临时文件，不能跟随旧文件或符号链接。
        tmp: Path | None = None
        try:
            if path.is_symlink():
                self._warn("目标为符号链接，跳过写入", path)
                return False
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self._dir,
                prefix=f".{path.name}.", suffix=".tmp", delete=False,
            ) as file:
                tmp = Path(file.name)
                json.dump(payload, file, ensure_ascii=False, indent=2)
            tmp.replace(path)
            return True
        except OSError as exc:
            self._warn("写入失败（忽略）", path, exc)
            return False
        finally:
            if tmp is not None:
                with contextlib.suppress(OSError):
                    tmp.unlink(missing_ok=True)
