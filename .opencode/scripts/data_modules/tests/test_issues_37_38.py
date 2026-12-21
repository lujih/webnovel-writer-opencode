#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GitHub issues #37 / #38 的回归测试。

- **#37**：`observer_settler` 仍丢弃数值变化行（`好评值 655 → 855`、
  `寿命 24 年 → 23 年`、`记忆 -1 段`），这些行常被 observer 放在
  「力量突破」段并注明【不是力量突破】。
- **#38**：`check-structural --intended-strand` 直接信任调用方传入的字符串，
  同一章传不同值可从 blocking 翻成 passed；应按章级合同判定，并对
  「卷纲计划内的长 quest 弧」给出与漂移不同的判定。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def _project(tmp_path: Path) -> Path:
    (tmp_path / ".webnovel").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".webnovel" / "state.json").write_text(
        json.dumps({"schema_version": "5.1", "progress": {}}), encoding="utf-8")
    return tmp_path


# ── #37 数值变化行 ───────────────────────────────────────────────────
class TestIssue37NumericChangeLines:
    def test_arrow_transition_with_notes(self):
        from data_modules.observer_settler import _parse_state_changes

        changes = _parse_state_changes(
            "好评值 655 → 855（周结算本周 +200）【数值变化，不是力量突破】")
        assert changes == [{"field": "好评值", "old": "655", "new": "855"}]

    def test_arrow_transition_with_unit(self):
        from data_modules.observer_settler import _parse_state_changes

        changes = _parse_state_changes("寿命 24 年 → 23 年")
        assert changes[0]["field"] == "寿命"
        assert changes[0]["old"] == "24 年"
        assert changes[0]["new"] == "23 年"

    def test_negative_memory_delta(self):
        from data_modules.observer_settler import _parse_state_changes

        changes = _parse_state_changes("记忆 -1 段")
        assert changes and changes[0]["field"] == "记忆"
        assert changes[0]["new"] == "-1段"

    def test_power_section_numeric_lines_become_events_and_deltas(self, tmp_path):
        from data_modules.observer_settler import settle

        root = _project(tmp_path)
        raw = root / "raw.txt"
        raw.write_text(
            "## 力量突破\n\n"
            "- 李速（entity_id: 李速）：好评值 655 → 855（周结算本周 +200）【数值变化，不是力量突破】\n"
            "- 李速（entity_id: 李速）：区域排名 168 → 150（二十二点整重排）【排名变化，不是力量突破】\n"
            "- 李速（entity_id: 李速）：卡里 2700 → 2950（尾款 250 到账）【钱财变化，不是力量突破】\n"
            "- 李速（entity_id: 李速）：寿命 24 年 → 23 年\n"
            "- 李速（entity_id: 李速）：记忆 -1 段\n",
            encoding="utf-8",
        )

        result = settle(raw, root, 60)
        assert not result.get("unparsed_lines"), result.get("unparsed_lines")
        fields = {d["field"] for d in result.get("state_deltas") or []}
        assert {"好评值", "区域排名", "卡里", "寿命", "记忆"} <= fields, fields

    def test_unparseable_lines_are_in_the_product(self, tmp_path):
        """无法解析的行必须进产物的机器可读字段，而不只是 stderr。"""
        from data_modules.observer_settler import settle

        root = _project(tmp_path)
        raw = root / "raw.txt"
        raw.write_text(
            "## 角色状态变化\n\n- 完全无法解析的一行\n",
            encoding="utf-8",
        )

        result = settle(raw, root, 1)
        assert result.get("unparsed_lines") == ["- 完全无法解析的一行"]


# ── #38 strand 判定 ──────────────────────────────────────────────────
def _strand_project(root: Path, contract_strand: str, planned_streak=()) -> None:
    (root / ".webnovel").mkdir(parents=True, exist_ok=True)
    (root / ".webnovel" / "state.json").write_text(json.dumps({
        "progress": {"current_chapter": 56, "chapter_status": {}},
        "protagonist_state": {"location": {"current": "x", "last_chapter": 56}},
        "strand_tracker": {
            "last_constellation_chapter": 50,
            "last_fire_chapter": 50,
            "history": [{"chapter": c, "dominant": "quest"} for c in range(48, 56)],
        },
    }), encoding="utf-8")
    chapters = root / ".story-system" / "chapters"
    chapters.mkdir(parents=True, exist_ok=True)
    (chapters / "chapter_056.json").write_text(
        json.dumps({"chapter_directive": {"strand": contract_strand}}), encoding="utf-8")
    for c in planned_streak:
        (chapters / f"chapter_{c:03d}.json").write_text(
            json.dumps({"chapter_directive": {"strand": "quest"}}), encoding="utf-8")


def _strand_check(result):
    return next(c for c in result["checks"] if c["name"] == "strand_balance")


class TestIssue38StrandComesFromContract:
    def test_conflicting_caller_value_is_blocked(self, tmp_path):
        from data_modules.structural_checker import run_checks

        _strand_project(tmp_path, "quest")
        check = _strand_check(run_checks(tmp_path, 56, intended_strand="constellation"))
        assert check["passed"] is False
        assert "不一致" in check["detail"]

    def test_contract_value_used_without_caller_input(self, tmp_path):
        from data_modules.structural_checker import run_checks

        _strand_project(tmp_path, "constellation")
        check = _strand_check(run_checks(tmp_path, 56))
        assert check["passed"] is True
        assert "constellation" in check["detail"]

    def test_planned_quest_arc_is_warning_not_blocking(self, tmp_path):
        """卷纲本来就排了长 quest 弧时，应可区分于写偏导致的漂移。"""
        from data_modules.structural_checker import run_checks

        _strand_project(tmp_path, "quest", planned_streak=range(48, 56))
        check = _strand_check(run_checks(tmp_path, 56))
        assert check["passed"] is True
        assert check["severity"] == "warning"
        assert "计划" in check["detail"]

    def test_unplanned_quest_arc_still_blocks(self, tmp_path):
        from data_modules.structural_checker import run_checks

        _strand_project(tmp_path, "quest")
        check = _strand_check(run_checks(tmp_path, 56))
        assert check["passed"] is False
