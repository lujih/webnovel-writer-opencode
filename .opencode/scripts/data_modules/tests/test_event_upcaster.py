#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""事件版本升级（upcasting）的回归测试。

背景：`.story-system/events/*.event.json` 是不可变历史。`StoryEvent.event_type`
是封闭 Literal，payload 形状一旦有真实事件就冻结。加版本号 + upcaster 链
是让 schema 能演进的唯一办法，且**翻译不回写磁盘**。

本文件钉住六条：
1. 历史事件（无 `schema_version`）按 LEGACY 处理，升级后带版本号；
2. upcast 是纯函数——不改传入 dict；
3. 单级与多级 upcaster 链都能跑通；
4. 缺 upcaster 时不抛异常，标 `_upcast_blocked_at`；
5. 版本超前（未来事件）标 `_future_event`，不试图降级；
6. 落盘字节不变（读一次不会改写事件文件）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from data_modules import event_upcaster as up  # noqa: E402
from data_modules.event_log_store import EventLogStore  # noqa: E402
from data_modules.story_event_schema import StoryEvent  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_registry():
    up.clear_registry()
    yield
    up.clear_registry()


def _event(**overrides) -> dict:
    base = {
        "event_id": "evt-1",
        "chapter": 3,
        "event_type": "character_state_changed",
        "subject": "xiaoyan",
        "payload": {"field": "realm", "new": "斗师"},
    }
    base.update(overrides)
    return base


class TestLegacyAndVersion:
    def test_missing_version_is_legacy(self):
        assert up.event_version(_event()) == up.LEGACY_EVENT_VERSION

    def test_upcast_adds_version_field(self):
        out = up.upcast(_event())
        assert out["schema_version"] == up.CURRENT_EVENT_SCHEMA_VERSION

    def test_illegal_version_falls_back_to_legacy(self):
        assert up.event_version(_event(schema_version="abc")) == up.LEGACY_EVENT_VERSION
        assert up.event_version(_event(schema_version=0)) == up.LEGACY_EVENT_VERSION


class TestPurity:
    def test_does_not_mutate_input(self):
        original = _event()
        snapshot = json.dumps(original, sort_keys=True)
        up.upcast(original)
        assert json.dumps(original, sort_keys=True) == snapshot

    def test_upcaster_does_not_leak_into_source(self, monkeypatch):
        source = _event()
        up.register(1, "character_state_changed", lambda e: {**e, "payload": {"new": "x"}})
        # patch 的是 `up` 这个对象本身：测试可能以 scripts.data_modules.* 或
        # data_modules.* 两种模块名加载，另 import 一份会拿到**另一个**实例。
        monkeypatch.setattr(up, "CURRENT_EVENT_SCHEMA_VERSION", 2)
        out = up.upcast(source)
        assert out["payload"]["new"] == "x"
        assert source["payload"]["new"] == "斗师"


class TestChains:
    def test_single_step_chain(self, monkeypatch):
        up.register(1, "character_state_changed",
                    lambda e: {**e, "payload": {**e["payload"], "added_v2": True}})
        monkeypatch.setattr(up, "CURRENT_EVENT_SCHEMA_VERSION", 2)
        out = up.upcast(_event())
        assert out["schema_version"] == 2
        assert out["payload"]["added_v2"] is True
        assert up.BLOCKED_MARKER not in out

    def test_multi_step_chain(self, monkeypatch):
        calls = []

        def v1_to_v2(e):
            calls.append(1)
            return {**e, "payload": {**e["payload"], "v2": True}}

        def v2_to_v3(e):
            calls.append(2)
            return {**e, "payload": {**e["payload"], "v3": True}}

        up.register(1, "*", v1_to_v2)
        up.register(2, "character_state_changed", v2_to_v3)
        monkeypatch.setattr(up, "CURRENT_EVENT_SCHEMA_VERSION", 3)
        out = up.upcast(_event())
        assert calls == [1, 2]
        assert out["schema_version"] == 3
        assert out["payload"] == {"field": "realm", "new": "斗师", "v2": True, "v3": True}

    def test_missing_upcaster_is_marked_not_raised(self, monkeypatch):
        monkeypatch.setattr(up, "CURRENT_EVENT_SCHEMA_VERSION", 5)
        out = up.upcast(_event())              # 没有任何注册
        assert out[up.BLOCKED_MARKER] == 1
        assert out["schema_version"] == 1

    def test_future_version_is_flagged_not_downgraded(self):
        out = up.upcast(_event(schema_version=99))
        assert out[up.FUTURE_MARKER] == 99
        assert out["schema_version"] == 99
        assert up.BLOCKED_MARKER not in out

    def test_upcast_many_skips_non_dict(self):
        out = up.upcast_many([_event(), "junk", None, _event(event_id="evt-2")])
        assert len(out) == 2


class TestPersistenceRoundTrip:
    def _project(self, tmp_path: Path) -> Path:
        (tmp_path / ".webnovel").mkdir(parents=True, exist_ok=True)
        (tmp_path / ".webnovel" / "state.json").write_text(
            json.dumps({"schema_version": "5.1", "progress": {}}), encoding="utf-8")
        return tmp_path

    def test_read_does_not_rewrite_event_file(self, tmp_path):
        """读路径只 upcast 到内存，磁盘字节必须不变——历史可审的依据。"""
        root = self._project(tmp_path)
        store = EventLogStore(root)
        store.write_events(1, [_event(chapter=1)])

        path = store.paths.event_json(1)
        before = path.read_bytes()
        events = store.read_events(1)
        after = path.read_bytes()

        assert before == after, "读取事件不得改写磁盘文件"
        assert events[0]["schema_version"] == up.CURRENT_EVENT_SCHEMA_VERSION

    def test_write_stamps_current_version(self, tmp_path):
        root = self._project(tmp_path)
        store = EventLogStore(root)
        store.write_events(2, [_event(chapter=2)])
        raw = json.loads(store.paths.event_json(2).read_text(encoding="utf-8"))
        assert raw[0]["schema_version"] == up.CURRENT_EVENT_SCHEMA_VERSION

    def test_legacy_file_on_disk_is_upgraded_in_memory(self, tmp_path):
        """模拟历史事件：磁盘上没有 schema_version 字段。"""
        root = self._project(tmp_path)
        store = EventLogStore(root)
        path = store.paths.event_json(3)
        path.parent.mkdir(parents=True, exist_ok=True)
        legacy = _event(chapter=3)
        path.write_text(json.dumps([legacy], ensure_ascii=False), encoding="utf-8")

        on_disk = json.loads(path.read_text(encoding="utf-8"))
        assert "schema_version" not in on_disk[0], "前置条件：磁盘上是旧形状"

        events = store.read_events(3)
        assert events[0]["schema_version"] == up.LEGACY_EVENT_VERSION


class TestStoryEventSchema:
    def test_accepts_dict_without_version(self):
        model = StoryEvent.model_validate(_event())
        assert model.schema_version == 1

    def test_rejects_zero_version(self):
        with pytest.raises(Exception):
            StoryEvent.model_validate(_event(schema_version=0))

    def test_round_trip_keeps_version(self):
        model = StoryEvent.model_validate(_event(schema_version=2))
        assert model.model_dump()["schema_version"] == 2
