# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later


"""任务的服务端目标和手动约束。与成本表、设备代次和运行中许可分开持久化。"""

from __future__ import annotations

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field

Goal = Literal["interactive", "batch"]


class Preferences(BaseModel):
    """None 表示未人工指定，交接页数 0 表示整册。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    objective: Literal["auto", "interactive", "batch"] = "auto"
    rotation: Literal["book", "batch"] | None = None
    leaves: int | None = Field(default=None, ge=1, le=4)
    gap_pages: int | None = Field(default=None, ge=1, le=4)
    handoff_pages: int | None = Field(default=None, ge=0, le=4)


class Schedule(BaseModel):
    """首次解析时只保存用于判断目标的交付数。None 尚未登记，0 表示数量未知。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    version: Literal["A1"]
    preferences: Preferences
    device: str = Field(pattern=r"^(auto|cpu|gpu:(0|[1-9][0-9]{0,2}))$")
    legacy: bool
    units: int | None = Field(ge=0)

    @property
    def objective(self) -> Goal:
        setting = self.preferences.objective
        if setting != "auto":
            return setting
        return "batch" if self.units and self.units > 1 else "interactive"

    @property
    def source(self) -> str:
        if self.legacy:
            return "legacy"
        if self.preferences.objective != "auto":
            return "server"
        return "units" if self.units else "unknown"

    def resolve(self, units: int) -> Self:
        if self.units is not None:
            return self
        return type(self).model_validate({**self.model_dump(), "units": units})

    @classmethod
    def capture(
        cls, preferences: Preferences, device: str, handoff_pages: int | None,
        *, legacy: bool = False,
    ) -> Self:
        if handoff_pages is not None:
            if preferences.handoff_pages not in (None, handoff_pages):
                raise ValueError("服务端指定了冲突的照片交接上限")
            preferences = Preferences.model_validate({
                **preferences.model_dump(), "handoff_pages": handoff_pages,
            })
        return cls(version="A1", preferences=preferences, device=device,
                   units=None, legacy=legacy)

    def constrain(self, current: Schedule) -> Self:
        """恢复任务时保留已固定的目标，执行参数同时受当前服务策略限制。"""
        if current.device != "auto" and self.device not in ("auto", current.device):
            raise ValueError("任务固定的画布设备与当前策略冲突")
        values = self.preferences.model_dump()
        for key, value in current.preferences.model_dump().items():
            if key != "objective" and value is not None:
                if values[key] not in (None, value):
                    raise ValueError("任务固定的调度窗口与当前策略冲突")
                values[key] = value
        return self.model_copy(update={
            "preferences": Preferences.model_validate(values),
            "device": current.device if self.device == "auto" else self.device,
        })
