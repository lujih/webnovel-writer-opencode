#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

from typing import Any, Dict, Literal

from pydantic import BaseModel, Field


class StoryEvent(BaseModel):
    event_id: str
    chapter: int = Field(ge=1)
    # 事件 schema 版本。历史事件没有这个字段，读入时由
    # `event_upcaster.upcast()` 按 LEGACY_EVENT_VERSION 补齐；
    # 写入时由 `EventLogStore.normalize_events()` 填当前版本。
    # 缺省值让 `StoryEvent(**legacy_dict)` 保持向后兼容。
    schema_version: int = Field(default=1, ge=1)
    event_type: Literal[
        "character_state_changed",
        "relationship_changed",
        "world_rule_revealed",
        "world_rule_broken",
        "power_breakthrough",
        "artifact_obtained",
        "entity_created",
        "entity_updated",
        "promise_created",
        "promise_paid_off",
        "open_loop_created",
        "open_loop_closed",
    ]
    subject: str
    payload: Dict[str, Any] = Field(default_factory=dict)
