# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""端到端脚本与吞吐基准共用的 Pipeline 生命周期和分册验收。"""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager

from docrestore.models import PipelineResult
from docrestore.pipeline.config import PipelineConfig
from docrestore.pipeline.pipeline import Pipeline
from docrestore.pipeline.scheduler import PipelineScheduler
from docrestore.utils.async_lifecycle import finish_before_cancel


@asynccontextmanager
async def pipeline_session(
    config: PipelineConfig,
) -> AsyncIterator[tuple[Pipeline, PipelineScheduler]]:
    """初始化中途也可能已经持有引擎，退出前统一释放。"""
    scheduler = PipelineScheduler(config.llm.max_concurrent_requests)
    pipeline = Pipeline(config)
    try:
        pipeline.set_llm_semaphore(scheduler.llm_semaphore)
        await pipeline.initialize()
        yield pipeline, scheduler
    finally:
        await finish_before_cancel(pipeline.shutdown(), propagate=(Exception,))


def require_success(results: Sequence[PipelineResult]) -> None:
    """分册失败可正常返回占位结果；按序号报告，不回显原始错误中的用户内容。"""
    if not results:
        raise RuntimeError("Pipeline 未返回任何分册")
    failed = [str(i) for i, result in enumerate(results, 1) if result.error]
    if failed:
        raise RuntimeError(f"Pipeline 处理失败，分册序号 {', '.join(failed)}")
