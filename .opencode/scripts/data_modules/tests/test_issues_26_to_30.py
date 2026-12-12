#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GitHub issues #26–#30 的回归测试（#31 的 write-guard 见 JS 侧测试）。

每条 issue 都是 4.6.4 上的真实故障，共同点是「本地流程能跑通、但产物与下游
合同对不上」——所以修复都以**产物形状**为断言对象，而不是"函数被调用过"。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


# ── #27 observer_settler: entities_appeared 必须是对象数组 ──────────────
class TestIssue27EntitiesAppeared:
    def test_settle_emits_object_array(self, tmp_path):
        """settler 产物必须直接满足 `ExtractionResult.entities_appeared: list[dict]`。"""
        from data_modules.chapter_commit_schema import ExtractionResult
        from data_modules.observer_settler import settle

        (tmp_path / ".webnovel").mkdir(parents=True, exist_ok=True)
        (tmp_path / ".webnovel" / "state.json").write_text(
            json.dumps({"schema_version": "5.1", "progress": {}}), encoding="utf-8")
        raw = tmp_path / "raw.txt"
        # observer 的原始事实行格式：`- 名字（entity_id：<id>）：描述`
        raw.write_text(
            "## 角色状态变化\n\n"
            "- 李速（entity_id：未知）：从 外卖员 到 规则持有者，绑定系统\n",
            encoding="utf-8",
        )
        result = settle(raw, tmp_path, 1)
        appeared = result.get("entities_appeared")
        assert isinstance(appeared, list) and appeared, result
        for item in appeared:
            assert isinstance(item, dict), f"#27 回归：出现了非对象条目 {item!r}"
            assert {"id", "type", "mentions", "confidence"} <= set(item)
        # 关键：整体能过提交侧 schema
        payload = {
            "accepted_events": result.get("accepted_events") or [],
            "state_deltas": result.get("state_deltas") or [],
            "entity_deltas": result.get("entity_deltas") or [],
            "entities_appeared": appeared,
            "scenes": [],
        }
        ExtractionResult.model_validate(payload)   # 不抛即通过


# ── #29 chapter_commit_schema: blocking_count 缺失时从 issues 推导 ───────
class TestIssue29BlockingCount:
    def test_missing_blocking_count_is_derived(self):
        from data_modules.chapter_commit_schema import ReviewResult

        result = ReviewResult.model_validate({
            "issues": [{"blocking": True}, {"blocking": False}, {"blocking": "true"}],
            "summary": "两条问题",
        })
        assert result.blocking_count == 2

    def test_explicit_value_is_respected(self):
        from data_modules.chapter_commit_schema import ReviewResult

        result = ReviewResult.model_validate({
            "blocking_count": 0, "issues": [{"blocking": True}],
        })
        assert result.blocking_count == 0, "显式给了值就尊重它，不被推导覆盖"

    def test_empty_issues_derives_zero(self):
        from data_modules.chapter_commit_schema import ReviewResult

        assert ReviewResult.model_validate({"issues": [], "summary": "ok"}).blocking_count == 0

    def test_arbitrary_object_is_still_rejected(self):
        """放宽 blocking_count 不等于让任意对象都算审查产物。"""
        from data_modules.chapter_commit_schema import ReviewResult

        with pytest.raises(Exception):
            ReviewResult.model_validate({"invalid": "data"})


# ── #28 story_system: 无 --chapter 时不得 KeyError ─────────────────────
class TestIssue28StorySystemPersist:
    def test_persist_without_chapter_does_not_raise(self, tmp_path, monkeypatch):
        """`--persist` 不带 `--chapter` 应持久化项目级种子，而不是抛 KeyError。"""
        import story_system
        from data_modules import story_contracts

        captured = {}

        def fake_persist(*, project_root, master_payload, chapter_payload, anti_patterns):
            captured["chapter_payload"] = chapter_payload
            captured["project_root"] = project_root

        monkeypatch.setattr(story_contracts, "persist_story_seed", fake_persist)
        monkeypatch.setattr(story_system, "persist_story_seed", fake_persist)

        class _Engine:
            def __init__(self, **_kwargs):
                pass

            def build(self, **_kwargs):
                return {
                    "master_setting": {"title": "测试书"},
                    "anti_patterns": [],
                    "chapter_brief": {"meta": {"chapter": 1}},
                }

        monkeypatch.setattr(story_system, "StorySystemEngine", _Engine)
        monkeypatch.setattr(story_system, "RuntimeContractBuilder", lambda _root: None)

        argv = ["story-system", "查询", "--project-root", str(tmp_path), "--persist"]
        monkeypatch.setattr(sys, "argv", argv)
        story_system.main()

        assert captured["chapter_payload"] is None, (
            "#28 回归：无 --chapter 时必须传 None，空 dict 会让 persist_story_seed 抛 KeyError('meta')"
        )


# ── #26 chapter_outline_loader: 文档写法的标签与加粗字段 ────────────────
class TestIssue26OutlineLabels:
    OUTLINE = """### 第1章 不存在的13号楼

- **目标**：送完最后一单。
- **章节起点（CBN）**：李速 | 接下 | 深夜最后一单
- **推进节点（CPNs）**：
  1. 李速 | 发现 | 地址不存在
  2. 李速 | 读到 | 规则第一条
- **章节终点（CEN）**：李速 | 绑定 | 系统
"""

    def test_parses_structured_nodes(self):
        from chapter_outline_loader import parse_chapter_plot_structure

        parsed = parse_chapter_plot_structure(self.OUTLINE)
        assert parsed.get("cbn"), "#26 回归：章节起点（CBN）未被识别"
        assert parsed.get("cen"), "#26 回归：章节终点（CEN）未被识别"
        assert len(parsed.get("cpns") or []) == 2, parsed.get("cpns")

    def test_cpns_are_not_split_by_pipe(self):
        from chapter_outline_loader import parse_chapter_plot_structure

        cpns = parse_chapter_plot_structure(self.OUTLINE)["cpns"]
        assert all("|" in item for item in cpns), (
            f"#26 回归：CPNs 被按 | 拆碎了 -> {cpns}"
        )


# ── #30 ssot verify: foreshadowing 读嵌套 / 事件专属字段降为 info ────────
class TestIssue30VerifyFieldScoping:
    def _project(self, tmp_path: Path, state: dict) -> Path:
        (tmp_path / ".webnovel").mkdir(parents=True, exist_ok=True)
        (tmp_path / ".story-system" / "events").mkdir(parents=True, exist_ok=True)
        (tmp_path / ".webnovel" / "state.json").write_text(
            json.dumps(state, ensure_ascii=False), encoding="utf-8")
        return tmp_path

    def test_nested_foreshadowing_is_counted(self, tmp_path):
        """`plot_threads.foreshadowing` 必须被计入——此前只读顶层恒报 0。"""
        from data_modules.ssot_enforcer import verify_consistency

        root = self._project(tmp_path, {
            "progress": {"chapter_status": {}},
            "plot_threads": {"foreshadowing": [{"content": "a"}, {"content": "b"}]},
        })
        drift = next(
            (d for d in verify_consistency(root) if d.get("field") == "foreshadowing"), None,
        )
        # state 有 2 条、事件 0 条：不该报「State has 0 loops」
        assert drift is None or drift.get("severity") == "info", drift

    def test_event_only_fields_are_info_not_warning(self, tmp_path):
        """`world_rules` / `reader_promises` 不由 state 持久化，缺失不算漂移。"""
        from data_modules.ssot_enforcer import verify_consistency

        root = self._project(tmp_path, {"progress": {"chapter_status": {}}})
        drifts = verify_consistency(root)
        for field in ("world_rules", "reader_promises"):
            entries = [d for d in drifts if d.get("field") == field]
            assert all(d.get("severity") == "info" for d in entries), entries

    def test_foreshadowing_routes_to_rebuild(self):
        """跨章累积字段的差额，单章 retry 修不了，应建议 rebuild。"""
        from data_modules.ssot_enforcer import (
            ACTION_REBUILD,
            annotate_direction,
        )

        drifts = annotate_direction([
            {"severity": "warning", "field": "foreshadowing",
             "detail": "State has 12 loops, event log projects 27"},
        ])
        assert drifts[0]["action"] == ACTION_REBUILD
