# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""在请求所属的槽内核对已授权的最终载荷，不给没有证明的部署猜上下文。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from docrestore.supervisor.base import ProcessTerminationError

logger = logging.getLogger(__name__)
# 不分配给提示或生成，用于结束标记和上下文边界。
GUARD = 32
_notices: ContextVar[set[str] | None] = ContextVar("request_budget", default=None)
REASONS = {
    "segment_limit": "精修正文超过分段上限且无法安全拆分",
    "context_unknown": "无法核实当前模型的完整请求计数或每槽上下文",
    "context_exceeded": "完整请求和输出预留超过当前模型的每槽上下文",
}


@contextmanager
def collect() -> Iterator[set[str]]:
    """一次分册及其并行块共用固定原因码，不能串入同一任务的另一册。"""
    reasons: set[str] = set()
    token = _notices.set(reasons)
    try:
        yield reasons
    finally:
        _notices.reset(token)


def reasons() -> tuple[str, ...]:
    return tuple(sorted(_notices.get() or ()))


def refused(code: str) -> None:
    group = _notices.get()
    if group is None or code not in group:
        logger.warning("未发出精修请求：%s", REASONS[code])
    if group is not None:
        group.add(code)


class BudgetError(RuntimeError):
    """上层按各自合同回退。无正文、端点、模型名、服务响应或认证字段。"""

    def __init__(self, code: str = "context_unknown") -> None:
        self.code = code
        refused(code)
        super().__init__(REASONS[code])


@dataclass(frozen=True)
class Count:
    prompt: int
    slot: int
    output: int | None = None
    slots: int = 1


# 只有可信服务执行器可提供。未开放按请求注入端点、预算或计数回读的接口。
Meter = Callable[[dict[str, object]], Awaitable[Count]]


async def authorize(counter: Meter | None, request: dict[str, object]) -> int:
    """处理同一请求的服务计数。禁止把 credentials、传输地址等交给模型计数器。"""
    if counter is None:
        raise BudgetError()
    payload = {k: v for k, v in request.items()
               if k not in {"api_key", "base_url", "timeout", "num_retries"}}
    try:
        count = await counter(deepcopy(payload))
    except (BudgetError, ProcessTerminationError):
        raise
    except Exception:
        raise BudgetError() from None
    if (not isinstance(count, Count)
            or type(count.prompt) is not int or type(count.slot) is not int
            or type(count.slots) is not int or count.slots < 1
            or (count.output is not None
                and (type(count.output) is not int or count.output <= 0))
            or min(count.prompt, count.slot) <= 0):
        raise BudgetError()
    available = count.slot - count.prompt - GUARD
    # 操作指定上限时须完整预留。无限制生成只使用剩余上下文，保留一次改写空间。
    requested = request.get("max_tokens")
    if requested is None:
        requested = count.output
    if requested is None:
        if available < max(1, count.prompt):
            raise BudgetError("context_exceeded")
        return available
    if type(requested) is not int or requested <= 0:
        raise BudgetError()
    if requested > available or (count.output is not None and requested > count.output):
        raise BudgetError("context_exceeded")
    return requested


class _Settings(BaseModel):
    model_config = ConfigDict(strict=True)
    n_ctx: int = Field(gt=0)
    params: dict[str, object] = Field(default_factory=dict)


class _Props(BaseModel):
    model_config = ConfigDict(strict=True)
    total_slots: int = Field(gt=0)
    default_generation_settings: _Settings
    chat_template: str = Field(min_length=1, repr=False)


class _Prompt(BaseModel):
    model_config = ConfigDict(strict=True)
    prompt: str = Field(min_length=1, repr=False)


class _Tokens(BaseModel):
    model_config = ConfigDict(strict=True)
    tokens: list[int] = Field(min_length=1, repr=False)


def _text_only(payload: dict[str, object], model: str) -> list[dict[str, str]]:
    if (payload.keys() - {"model", "messages", "max_tokens"}
            or payload.get("model") != "openai/" + model):
        raise BudgetError()
    entries = payload.get("messages")
    if not isinstance(entries, list) or not entries:
        raise BudgetError()
    messages = []
    for m in entries:
        if (not isinstance(m, dict) or m.keys() != {"role", "content"}
                or m["role"] not in ("user", "system", "assistant")
                or not isinstance(m["content"], str)):
            raise BudgetError()
        messages.append({"role": m["role"], "content": m["content"]})
    return messages


async def _props(client: httpx.AsyncClient) -> _Props:
    response = await client.get("/props")
    response.raise_for_status()
    return _Props.model_validate_json(response.content)


async def fixed_slot(
    client: httpx.AsyncClient, model: str, payload: dict[str, object],
) -> Count:
    """仅专用 llama.cpp 使用。n_ctx 是每个槽的生效值，不能乘以并发槽数。"""
    messages = _text_only(payload, model)
    try:
        async with asyncio.timeout(15):
            props = await _props(client)
            response = await client.post("/apply-template", json={"messages": messages})
            response.raise_for_status()
            rendered = _Prompt.model_validate_json(response.content)
            reply = await client.post("/tokenize", json={
                "content": rendered.prompt, "add_special": True, "parse_special": True,
            })
            reply.raise_for_status()
            token_ids = _Tokens.model_validate_json(reply.content)
            if props != await _props(client):
                raise BudgetError()
    except (ValidationError, httpx.HTTPError, TimeoutError):
        raise BudgetError() from None
    settings = props.default_generation_settings
    limit = settings.params.get("n_predict", -1)
    if type(limit) is not int or limit == 0 or limit < -2:
        raise BudgetError()
    return Count(len(token_ids.tokens), settings.n_ctx, limit if limit > 0 else None,
                 props.total_slots)
