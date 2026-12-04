#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""事件版本升级（upcasting）。

## 为什么需要

`.story-system/events/*.event.json` 是**不可变历史**。一旦有了真实事件，
`StoryEvent.event_type` 的封闭字面量集合与 `payload` 的形状就冻结了——
改 schema 会让「旧事件 + 新代码」变成混合体，`rebuild_state_json()` 用它
不认识的形状回放，结果既不是旧逻辑也不是新逻辑。

行业做法（[Event Schema Evolution](https://earezki.com/books/event-sourcing-and-cqrs-in-practice/ch12/)）：
事件存 `schema_version`，**加载时**沿 upcaster 链逐级升级到当前版本，
**翻译结果不回写磁盘**。本模块实现这一层。

## 关键约定

1. `upcast()` 是**纯函数**：不修改传入的 dict，返回新 dict。
2. **永不回写**：`upcast` 只发生在读取路径。事件文件与 `story_events` 表
   保持原始字节，历史可审。
3. 缺 `schema_version` 的历史事件视为 `LEGACY_EVENT_VERSION`（=1），所以
   v1 上线这一刻**零行为变化**——所有现有事件都是 1，链为空。
4. 找不到对应 upcaster 时**不抛异常**：原样返回并标 `_upcast_blocked_at`，
   由 `ssot verify` 报「有事件无法升级」。抛异常会让一条旧事件阻断整次回放。
5. 版本高于当前（未来事件）标 `_future_event`：不试图降级，也不静默吞掉。

## 怎么加一个新版本

```python
register(1, "character_state_changed", lambda e: {**e, "payload": {**e["payload"], "new_key": ...}})
CURRENT_EVENT_SCHEMA_VERSION = 2
```

`event_type="*"` 表示对所有事件类型生效的全局升级（如字段重命名）。
"""
from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, Tuple

#: 当前代码理解的事件 schema 版本。加 upcaster 时同步 +1。
CURRENT_EVENT_SCHEMA_VERSION = 1

#: 没有 `schema_version` 字段的历史事件视为这一版。
LEGACY_EVENT_VERSION = 1

#: 找不到 upcaster 时写入的标记（供 `ssot verify` 报告）。
BLOCKED_MARKER = "_upcast_blocked_at"

#: 事件版本高于当前代码时写入的标记。
FUTURE_MARKER = "_future_event"

_REGISTRY: Dict[Tuple[int, str], Callable[[Dict[str, Any]], Dict[str, Any]]] = {}


def register(
    from_version: int,
    event_type: str,
    fn: Callable[[Dict[str, Any]], Dict[str, Any]],
) -> None:
    """注册「从 `from_version` 升到 `from_version + 1`」的转换。

    `event_type="*"` 表示对所有类型生效。同一 `(version, type)` 重复注册
    会覆盖——便于测试；生产代码里每个版本应只注册一次。
    """
    _REGISTRY[(int(from_version), str(event_type))] = fn


def clear_registry() -> None:
    """清空注册表（测试用）。"""
    _REGISTRY.clear()


def registered_versions() -> List[Tuple[int, str]]:
    """已注册的 (版本, 事件类型) 列表，按版本升序。"""
    return sorted(_REGISTRY)


def event_version(event: Dict[str, Any]) -> int:
    """事件声明的 schema 版本；缺失或非法时按 LEGACY 处理。"""
    raw = event.get("schema_version")
    try:
        version = int(raw)
    except (TypeError, ValueError):
        return LEGACY_EVENT_VERSION
    return version if version >= 1 else LEGACY_EVENT_VERSION


def upcast(event: Dict[str, Any]) -> Dict[str, Any]:
    """把一条事件升级到 `CURRENT_EVENT_SCHEMA_VERSION`（纯函数）。

    返回值总是带 `schema_version`。无法升级时带 `BLOCKED_MARKER`，
    版本超前时带 `FUTURE_MARKER`——两者都不抛异常。
    """
    if not isinstance(event, dict):
        return event  # type: ignore[return-value]

    current = dict(event)
    version = event_version(current)
    current["schema_version"] = version

    if version > CURRENT_EVENT_SCHEMA_VERSION:
        current[FUTURE_MARKER] = version
        return current

    blocked_at = None
    while version < CURRENT_EVENT_SCHEMA_VERSION:
        etype = str(current.get("event_type") or "")
        fn = _REGISTRY.get((version, etype)) or _REGISTRY.get((version, "*"))
        if fn is None:
            blocked_at = version
            break
        upgraded = fn(dict(current))
        if not isinstance(upgraded, dict):
            # upcaster 返回了非 dict：当失败处理，保持原事件可读
            blocked_at = version
            break
        current = dict(upgraded)
        version += 1
        current["schema_version"] = version

    if blocked_at is not None:
        current[BLOCKED_MARKER] = blocked_at
    else:
        current.pop(BLOCKED_MARKER, None)
    return current


def upcast_many(events: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """批量升级；非 dict 项原样丢弃为 `{}` 之外的形状（不吞异常）。"""
    out: List[Dict[str, Any]] = []
    for event in events or []:
        if isinstance(event, dict):
            out.append(upcast(event))
    return out
