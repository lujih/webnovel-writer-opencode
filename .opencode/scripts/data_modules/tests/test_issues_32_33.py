#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GitHub issues #32 / #33 的回归测试。

两条都是 4.6.5 上的实测故障：

- **#32**：`章内跨度：1.5 小时` 变成 `5 小时`——去编号前缀的正则把小数点的
  「1.」当成列表编号吃掉了。
- **#33**：关系行 `A ↔ B：…` 一条都进不了投影（正则要求「关系从X变为Y」这种
  固定措辞），且事件被 Pydantic 丢弃时只给数字、不给原因。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


# ── #32 小数跨度被截断 ────────────────────────────────────────────────
class TestIssue32DecimalSpan:
    @pytest.mark.parametrize("raw,expected", [
        ("1.5 小时", "1.5 小时"),
        ("2.5 小时", "2.5 小时"),
        ("0.5 小时", "0.5 小时"),
        ("12.5%", "12.5%"),
    ])
    def test_decimal_is_preserved(self, raw, expected):
        from chapter_outline_loader import _clean_plot_line

        assert _clean_plot_line(raw) == expected, (
            f"#32 回归：{raw!r} 被截断成 {_clean_plot_line(raw)!r}"
        )

    @pytest.mark.parametrize("raw,expected", [
        ("1. 章节目标", "章节目标"),
        ("3、条目", "条目"),
        ("12. 第十二项", "第十二项"),
    ])
    def test_list_numbering_still_stripped(self, raw, expected):
        """去掉 (?!\\d) 之后，正常的列表编号仍要能删。"""
        from chapter_outline_loader import _clean_plot_line

        assert _clean_plot_line(raw) == expected

    def test_directive_span_end_to_end(self, tmp_path):
        """从章纲到 directive 的整条链：`1.5 小时` 不该变成 `5 小时`。"""
        from chapter_outline_loader import parse_chapter_execution_directive

        outline = "### 第1章 试\n\n- 章内跨度：1.5 小时\n"
        directive = parse_chapter_execution_directive(outline)
        assert directive.get("chapter_span") == "1.5 小时", directive


# ── #33 关系行与丢弃诊断 ──────────────────────────────────────────────
RELATION_RAW = """## 关系变化

- 李速 ↔ 老陈：从“排行榜上的名字（第三单后的间接关联）”变为“驿站面对面交谈”
- 李速 ↔ 马德彪：新识；站长按住他手腕、撕掉红单并称“新手保护”

## 角色状态变化

- 李速（entity_id：未知）：评定：见习一星
"""


def _project(tmp_path: Path) -> Path:
    (tmp_path / ".webnovel").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".webnovel" / "state.json").write_text(
        json.dumps({"schema_version": "5.1", "progress": {}}), encoding="utf-8")
    return tmp_path


class TestIssue33RelationshipLines:
    def test_arrow_lines_become_relationship_events(self, tmp_path):
        from data_modules.observer_settler import settle

        root = _project(tmp_path)
        raw = root / "raw.txt"
        raw.write_text(RELATION_RAW, encoding="utf-8")

        result = settle(raw, root, 3)
        relation_events = [
            e for e in result.get("accepted_events") or []
            if e.get("event_type") == "relationship_changed"
        ]
        assert len(relation_events) == 2, result.get("unparsed_lines")
        assert not result.get("unparsed_lines"), (
            f"#33 回归：关系行仍未被解析 -> {result.get('unparsed_lines')}"
        )

    def test_transition_wording_is_extracted(self, tmp_path):
        from data_modules.observer_settler import settle

        root = _project(tmp_path)
        raw = root / "raw.txt"
        raw.write_text(RELATION_RAW, encoding="utf-8")

        events = [
            e for e in settle(raw, root, 3).get("accepted_events") or []
            if e.get("event_type") == "relationship_changed"
        ]
        by_subject = {e["payload"]["to_entity"]: e for e in events}
        # 「从X变为Y」→ 类型取 Y
        assert "面对面交谈" in by_subject["老陈"]["payload"]["relationship_type"]
        # 「新识；…」→ 类型取首个分句
        assert by_subject["马德彪"]["payload"]["relationship_type"] == "新识"

    def test_entity_deltas_are_produced(self, tmp_path):
        """关系事件必须能产出 entity_deltas——旧实现里这个列表恒为 0。"""
        from data_modules.observer_settler import settle

        root = _project(tmp_path)
        raw = root / "raw.txt"
        raw.write_text(RELATION_RAW, encoding="utf-8")

        deltas = settle(raw, root, 3).get("entity_deltas") or []
        assert len(deltas) == 2, deltas
        assert all({"from_entity", "to_entity", "relationship_type"} <= set(d) for d in deltas)


class TestIssue33DropDiagnostics:
    def test_dropped_events_carry_reason(self, tmp_path):
        """丢弃时不能只给数字：要能看出「哪类事件、因为什么」。"""
        from data_modules import observer_settler

        root = _project(tmp_path)
        raw = root / "raw.txt"
        raw.write_text("## 角色状态变化\n\n- 李速（entity_id：未知）：评定：见习一星\n",
                       encoding="utf-8")

        # 让 StoryEvent 校验必然失败，验证诊断路径
        original = observer_settler.StoryEvent

        class _AlwaysFails:
            @staticmethod
            def model_validate(_payload):
                raise ValueError("event_type 不在允许集合内")

        observer_settler.StoryEvent = _AlwaysFails
        try:
            result = observer_settler.settle(raw, root, 3)
        finally:
            observer_settler.StoryEvent = original

        assert result.get("dropped_events"), result
        assert result.get("dropped_by_type"), "缺按类型汇总"
        assert result.get("dropped_details"), "缺丢弃原因"
        assert "event_type 不在允许集合内" in result["dropped_details"][0]["error"]


class TestIssue33ResidualFixes:
    """#33 的剩余根因：新实体事件被 Pydantic 全丢 + 非冒号状态描述无 delta。"""

    def test_entity_created_survives_validation_and_carries_type(self, tmp_path):
        from data_modules.observer_settler import settle

        root = _project(tmp_path)
        raw = root / "raw.txt"
        raw.write_text(
            "## 新出场实体\n\n"
            "- 王五（类型：角色，entity_id: 新）：驿站新客\n"
            "- 驿站掌柜（类型：角色，entity_id: 新）：值守驿站\n",
            encoding="utf-8",
        )

        result = settle(raw, root, 3)
        created = [
            e for e in result.get("accepted_events") or []
            if e.get("event_type") == "entity_created"
        ]
        assert len(created) == 2, (
            f"entity_created 仍被 StoryEvent 丢弃: {result.get('dropped_by_type')}"
        )
        assert not result.get("dropped_events"), result.get("dropped_details")

        appeared = {item["id"]: item for item in result.get("entities_appeared") or []}
        assert appeared["王五"]["type"] == "角色"
        assert appeared["驿站掌柜"]["type"] == "角色"

    def test_numeric_and_remaining_state_lines_become_deltas(self, tmp_path):
        from data_modules.observer_settler import settle

        root = _project(tmp_path)
        raw = root / "raw.txt"
        raw.write_text(
            "## 角色状态变化\n\n"
            "- 李速（entity_id：未知）：奖励：好评值 +3\n"
            "- 李速（entity_id：未知）：「迟到豁免」剩余次数 0\n",
            encoding="utf-8",
        )

        result = settle(raw, root, 3)
        deltas = result.get("state_deltas") or []
        by_field = {d["field"]: d for d in deltas}
        assert "好评值 +3" in by_field["奖励"]["new"]
        assert by_field["迟到豁免.剩余次数"]["new"] == "0"
        assert by_field["迟到豁免.剩余次数"]["entity_id"] == "李速"

    def test_state_line_without_entity_id_segment_is_tolerated(self, tmp_path):
        """observer 偶尔漏写（entity_id: …）括号段，不能整行丢弃。"""
        from data_modules.observer_settler import settle

        root = _project(tmp_path)
        raw = root / "raw.txt"
        raw.write_text(
            "## 角色状态变化\n\n- 李速：评定：见习一星\n",
            encoding="utf-8",
        )

        result = settle(raw, root, 3)
        assert not result.get("unparsed_lines"), result.get("unparsed_lines")
        deltas = result.get("state_deltas") or []
        assert deltas and deltas[0]["new"] == "见习一星"
