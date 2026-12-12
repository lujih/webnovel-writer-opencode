#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""`ssot verify` 的漂移方向化。

## 为什么需要方向

`verify` 报「漂移」时，两种成因的处置**完全相反**：

- **投影落后**（事件有、state 缺）：`projections retry` 或 `rebuild` 都能修；
- **事件缺失**（state 有、事件无）：**rebuild 会删数据**——它只按事件重建。

行业结论是「不要用 rebuild 修写侧 bug」。把这条只写在文档里不够：看到漂移
最自然的动作仍然是 rebuild。所以方向必须进结构化输出。

## 真书实测（2026-12-04，凡尘之舞）

31 章标记 `chapter_committed`，事件日志只覆盖 15 章 → **17 章**（第 35 章起）
在 state 里有投影、事件日志里没有事件。在此之前 `verify` 只报 3 条
「事件有、state 缺」的 warning，全部指向 retry，**没有任何信号提示
rebuild 会删掉那 17 章的投影**。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from data_modules.ssot_enforcer import (  # noqa: E402
    ACTION_REBUILD,
    ACTION_RETRY,
    ACTION_UPGRADE,
    DIRECTION_READ_MODEL_LAGGING,
    DIRECTION_UNKNOWN_EVENT,
    annotate_direction,
    format_verify_report,
    verify_consistency,
)


def _project(tmp_path: Path) -> Path:
    (tmp_path / ".webnovel").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".story-system" / "events").mkdir(parents=True, exist_ok=True)
    return tmp_path


def _state(root: Path, payload: dict) -> None:
    (root / ".webnovel" / "state.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _event(root: Path, seq: int, chapter: int, *, event_type="character_state_changed") -> None:
    path = root / ".story-system" / "events" / f"{seq:06d}.event.json"
    path.write_text(json.dumps({
        "event_id": f"evt-{seq}",
        "chapter": chapter,
        "event_type": event_type,
        "subject": "xiaoyan",
        "payload": {"field": "realm", "new": "斗师"},
    }, ensure_ascii=False), encoding="utf-8")


def _find(drifts: list[dict], direction: str) -> list[dict]:
    return [d for d in drifts if d.get("direction") == direction]


class TestReadModelLagging:
    def test_missing_chapter_in_state_is_lagging(self, tmp_path):
        """`chapter_status` 只由 `chapter_status_changed` 事件产生——
        用别的类型构造不出「投影落后」，会得到 consistent。"""
        root = _project(tmp_path)
        _state(root, {"progress": {"chapter_status": {}}})
        path = root / ".story-system" / "events" / "000001.event.json"
        path.write_text(json.dumps({
            "event_id": "evt-1", "chapter": 3, "seq": 1,
            "timestamp": "2026-01-01T00:00:00Z",
            "event_type": "chapter_status_changed", "subject": "chapter_3",
            "payload": {"status": "chapter_committed"},
        }, ensure_ascii=False), encoding="utf-8")
        drifts = verify_consistency(root)
        lagging = _find(drifts, DIRECTION_READ_MODEL_LAGGING)
        assert lagging, drifts
        assert all(d["action"] in (ACTION_RETRY, ACTION_REBUILD) for d in lagging)

    def test_foreshadowing_gap_routes_to_rebuild(self, tmp_path):
        """foreshadowing 是跨章累积字段：单章 retry 补不齐历史差额（issue #30），
        所以建议直接 rebuild——它重放全部事件重建 plot_threads。"""
        root = _project(tmp_path)
        _state(root, {"foreshadowing": []})
        _event(root, 1, 1, event_type="open_loop_created")
        drift = next(d for d in verify_consistency(root) if d.get("field") == "foreshadowing")
        assert drift["direction"] == DIRECTION_READ_MODEL_LAGGING
        assert drift["action"] == ACTION_REBUILD


class TestUnknownEvent:
    def test_unknown_type_routes_to_upgrade(self, tmp_path):
        root = _project(tmp_path)
        _state(root, {"progress": {"chapter_status": {}}})
        _event(root, 1, 1, event_type="totally_new_event")
        drifts = verify_consistency(root)
        unknown = _find(drifts, DIRECTION_UNKNOWN_EVENT)
        assert unknown, drifts
        assert unknown[0]["action"] == ACTION_UPGRADE


class TestAnnotationRules:
    def test_info_entries_carry_no_action(self):
        drifts = annotate_direction([
            {"severity": "info", "field": "entities_v3", "detail": "已迁到 index.db"},
        ])
        assert drifts[0]["direction"] == "none"
        assert drifts[0]["action"] == "none"
        assert drifts[0]["action_hint"] == ""

    def test_legacy_dict_routes_to_rebuild(self):
        drifts = annotate_direction([
            {"severity": "warning", "field": "progress.chapter_status",
             "detail": "chapter_status 含 legacy dict 形状 {…}（旧版 rebuild 产物）"},
        ])
        assert drifts[0]["action"] == ACTION_REBUILD

    def test_explicit_direction_is_preserved(self):
        drifts = annotate_direction([
            {"severity": "warning", "field": "progress.chapter_status",
             "direction": DIRECTION_UNKNOWN_EVENT, "action": ACTION_UPGRADE,
             "detail": "显式标注"},
        ])
        assert drifts[0]["direction"] == DIRECTION_UNKNOWN_EVENT
        assert drifts[0]["action_hint"], "显式条目也要有 hint"

    def test_consistent_project_reports_info(self, tmp_path):
        root = _project(tmp_path)
        _state(root, {"progress": {"chapter_status": {}}})
        drifts = verify_consistency(root)
        assert len(drifts) == 1
        assert drifts[0]["severity"] == "info"
        assert "consistent" in format_verify_report(drifts)


class TestCliJson:
    def test_json_carries_direction_fields(self, tmp_path):
        """未知事件类型是最稳的构造：不依赖 chapter_status 的合并语义。"""
        root = _project(tmp_path)
        _state(root, {"progress": {"chapter_status": {}}})
        _event(root, 1, 1, event_type="totally_new_event")
        result = subprocess.run(
            [sys.executable, str(SCRIPTS / "webnovel.py"), "ssot", "verify",
             "--project-root", str(root), "--json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120,
        )
        assert result.returncode == 1, result.stderr
        payload = json.loads(result.stdout)
        entry = next(d for d in payload if d.get("direction") == DIRECTION_UNKNOWN_EVENT)
        assert entry["action"] == ACTION_UPGRADE
        assert entry["action_hint"]
