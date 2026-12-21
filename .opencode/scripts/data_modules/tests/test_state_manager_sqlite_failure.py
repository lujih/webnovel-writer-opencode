"""save_state 的写盘顺序风险（2026-12-21 审查 CODE-1）。

旧实现先把 `entities_v3` / `alias_index` / `state_changes` /
`structured_relationships` 从 state.json 里 pop 掉并**写盘**，之后才同步
SQLite；同步失败时只恢复**内存**里的 pending，进程一退这些字段就只剩
.bak / 事件日志可恢复。
"""
import json

import pytest

from data_modules.config import DataModulesConfig
from data_modules.state_manager import StateManager


@pytest.fixture
def project(tmp_path):
    cfg = DataModulesConfig.from_project_root(tmp_path)
    cfg.ensure_dirs()
    return cfg


MIGRATED_FIELDS = (
    "entities_v3", "alias_index", "state_changes", "structured_relationships",
)


def test_sync_failure_restores_migrated_fields(project):
    original = {
        "progress": {"current_chapter": 1, "total_words": 10},
        "entities_v3": {"a": {"id": "a", "name": "甲"}},
        "alias_index": {"甲": "a"},
        "state_changes": [{"entity_id": "a", "field": "realm", "new": "斗师"}],
        "structured_relationships": [{"from": "a", "to": "b"}],
    }
    project.state_file.write_text(
        json.dumps(original, ensure_ascii=False), encoding="utf-8")

    manager = StateManager(project, enable_sqlite_sync=False)
    manager._pending_progress_chapter = 2
    manager._sync_to_sqlite = lambda: False   # 模拟 SQLite 写失败

    result = manager.save_state()

    assert result == {"saved": True, "sqlite_sync_ok": False}
    on_disk = json.loads(project.state_file.read_text(encoding="utf-8"))
    for field in MIGRATED_FIELDS:
        assert field in on_disk, f"SQLite 同步失败后 {field} 从 state.json 消失了"
        assert on_disk[field] == original[field]
    assert on_disk["progress"]["current_chapter"] == 2


def test_sync_success_still_prunes_migrated_fields(project):
    project.state_file.write_text(json.dumps({
        "progress": {"current_chapter": 1},
        "entities_v3": {"a": {"id": "a"}},
    }), encoding="utf-8")
    manager = StateManager(project, enable_sqlite_sync=False)
    manager._pending_progress_chapter = 2
    manager._sync_to_sqlite = lambda: True

    result = manager.save_state()

    assert result["sqlite_sync_ok"] is True
    on_disk = json.loads(project.state_file.read_text(encoding="utf-8"))
    assert "entities_v3" not in on_disk, "同步成功时仍应把已迁移字段移出 state.json"
