#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GitHub issues #39 / #40 / #41 / #42 / #30（第二轮 reopen）的回归测试。

- **#39**：`strand_tracker` 不记录混合章（`Quest + Constellation`）的次要 strand，
  数章后 `check-structural` 误报 constellation 超限。
- **#40**：`fulfillment_result` 偶尔缺 `extra_nodes`，precommit 报 schema_error 阻断。
- **#41**：`chapter-writer-agent` 声称已写入但文件不存在 → 提示词强制「实际写盘 +
  用 python 校验后回报路径/字节数」，skill 主流程校验失败自动重试一次。
- **#42**：`context-agent` 只在回复里描述任务书、不落盘 → 授予 edit 权限，任务书
  必须写入 `.webnovel/tmp/chapter_{NNN}_task_sheet.md` 并回报字节数，skill 校验。
- **#30（追加）**：`artifacts` 由 `artifact_obtained` 事件回放/索引投影产出，不由
  增量 state 投影持久化；`ssot verify` 把它当 state 字段对比并建议 retry 是误报。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

REPO_ROOT = Path(__file__).resolve().parents[4]
AGENTS_DIR = REPO_ROOT / ".opencode" / "agents"
SKILLS_DIR = REPO_ROOT / ".opencode" / "skills"
SCRIPTS = REPO_ROOT / ".opencode" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def _state(root: Path) -> dict:
    return json.loads((root / ".webnovel" / "state.json").read_text(encoding="utf-8"))


def _base_project(root: Path) -> Path:
    (root / ".webnovel").mkdir(parents=True, exist_ok=True)
    (root / ".webnovel" / "state.json").write_text(
        json.dumps({"schema_version": "5.1", "progress": {"chapter_status": {}}}),
        encoding="utf-8",
    )
    return root


def _write_contract(root: Path, chapter: int, strand: str) -> None:
    chapters = root / ".story-system" / "chapters"
    chapters.mkdir(parents=True, exist_ok=True)
    (chapters / f"chapter_{chapter:03d}.json").write_text(
        json.dumps({"chapter_directive": {"strand": strand}}, ensure_ascii=False),
        encoding="utf-8",
    )


def _apply_chapter(root: Path, chapter: int, dominant_strand: str) -> dict:
    from data_modules.state_projection_writer import StateProjectionWriter

    result = StateProjectionWriter(root).apply({
        "meta": {"status": "accepted", "chapter": chapter},
        "state_deltas": [],
        "accepted_events": [],
        "extraction_result": {"dominant_strand": dominant_strand},
    })
    return result


# ── #39 混合 strand ──────────────────────────────────────────────────
class TestIssue39StrandParsing:
    def test_mixed_strand_parsed_into_ordered_list(self):
        from data_modules.strand_utils import canonical_strand, dominant_strand, parse_strands

        assert parse_strands("Quest + Constellation") == ["quest", "constellation"]
        assert parse_strands("主线 / 世界观线") == ["quest", "constellation"]
        assert parse_strands("Fire（次要）+ Quest") == ["fire", "quest"]
        assert parse_strands(["quest", "fire"]) == ["quest", "fire"]
        assert dominant_strand("Quest + Constellation") == "quest"
        assert canonical_strand("Quest+Constellation") == "quest+constellation"
        assert parse_strands("") == []
        assert parse_strands("不是任何线") == []

    def test_projection_records_secondary_strand_of_mixed_chapter(self, tmp_path):
        _base_project(tmp_path)
        result = _apply_chapter(tmp_path, 74, "Quest + Constellation")

        tracker = _state(tmp_path)["strand_tracker"]
        assert result["strand_tracker"] is True
        assert tracker["current_dominant"] == "quest"
        assert tracker["last_quest_chapter"] == 74
        assert tracker["last_constellation_chapter"] == 74, (
            "混合章的次要 strand 必须刷新 last_constellation_chapter（#39）"
        )
        row = tracker["history"][-1]
        assert row == {
            "chapter": 74,
            "dominant": "quest",
            "strands": ["quest", "constellation"],
        }

    def test_reapplying_mixed_chapter_replaces_all_strands(self, tmp_path):
        _base_project(tmp_path)
        _apply_chapter(tmp_path, 70, "Quest")
        _apply_chapter(tmp_path, 74, "Quest + Constellation")
        assert _state(tmp_path)["strand_tracker"]["last_constellation_chapter"] == 74

        _apply_chapter(tmp_path, 74, "Quest")
        tracker = _state(tmp_path)["strand_tracker"]
        assert tracker["last_constellation_chapter"] == 0, (
            "重跑并把混合章改成纯 quest 后，次要 strand 的 last 记录必须回退"
        )
        assert tracker["history"][-1] == {"chapter": 74, "dominant": "quest"}

    def test_settler_reads_mixed_contract_strand(self, tmp_path):
        from data_modules.observer_settler import settle

        root = _base_project(tmp_path)
        _write_contract(root, 74, "Quest + Constellation")
        raw = root / "raw.txt"
        raw.write_text("## 角色状态变化\n\n- 萧炎 境界 斗者 → 斗师\n", encoding="utf-8")

        result = settle(raw, root, 74)
        assert result["dominant_strand"] == "quest+constellation"

    def test_structural_contract_accepts_mixed_strand(self, tmp_path):
        from data_modules.structural_checker import _contract_strand

        _base_project(tmp_path)
        _write_contract(tmp_path, 74, "Quest + Constellation")
        assert _contract_strand(tmp_path, 74) == "quest+constellation"

    def test_mixed_chapter_prevents_false_constellation_block(self, tmp_path):
        """第 74 章混合（Quest + Constellation）后，第 75 章不应再报 constellation 超限。"""
        from data_modules.structural_checker import run_checks

        _base_project(tmp_path)
        state = _state(tmp_path)
        state["strand_tracker"] = {
            "last_quest_chapter": 73,
            "last_fire_chapter": 60,
            "last_constellation_chapter": 65,
            "current_dominant": "quest",
            "chapters_since_switch": 8,
            "history": [
                {"chapter": c, "dominant": "quest"} for c in range(66, 74)
            ],
        }
        (tmp_path / ".webnovel" / "state.json").write_text(
            json.dumps(state, ensure_ascii=False), encoding="utf-8")
        # 第 74 章合同为混合，投影记录后 last_constellation → 74
        _write_contract(tmp_path, 74, "Quest + Constellation")
        _apply_chapter(tmp_path, 74, "Quest + Constellation")
        assert _state(tmp_path)["strand_tracker"]["last_constellation_chapter"] == 74
        _write_contract(tmp_path, 75, "fire")

        result = run_checks(tmp_path, 75, intended_strand="fire")
        check = next(c for c in result["checks"] if c["name"] == "strand_balance")
        assert "constellation 已" not in check.get("detail", ""), check
        assert check["passed"] is True, check

    def test_caller_json_accepts_mixed_strand_via_skill_runner(self, tmp_path):
        """`skill_runner check-structural --intended-strand` 不得再因组合值报 invalid choice。"""
        _base_project(tmp_path)
        _write_contract(tmp_path, 75, "quest + constellation")
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", str(SCRIPTS / "skill_runner.py"),
             "check-structural", "--project-root", str(tmp_path),
             "--chapter", "75", "--intended-strand", "quest + constellation",
             "--format", "json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
        )
        assert "invalid choice" not in (proc.stderr or ""), proc.stderr
        assert proc.returncode in (0, 1), proc.stderr
        json.loads(proc.stdout)


# ── #40 extra_nodes ─────────────────────────────────────────────────
class TestIssue40FulfillmentExtraNodes:
    def _full(self):
        return {
            "planned_nodes": ["发现陷阱"],
            "covered_nodes": ["发现陷阱"],
            "missed_nodes": [],
        }

    def test_missing_extra_nodes_defaults_to_empty_list(self):
        from data_modules.chapter_commit_schema import FulfillmentResult

        model = FulfillmentResult.model_validate(self._full())
        assert model.extra_nodes == []

    def test_none_extra_nodes_defaults_to_empty_list(self):
        from data_modules.chapter_commit_schema import FulfillmentResult

        model = FulfillmentResult.model_validate({**self._full(), "extra_nodes": None})
        assert model.extra_nodes == []

    def test_valid_extra_nodes_kept(self):
        from data_modules.chapter_commit_schema import FulfillmentResult

        model = FulfillmentResult.model_validate({**self._full(), "extra_nodes": ["额外"]})
        assert model.extra_nodes == ["额外"]

    def test_other_required_fields_still_required(self):
        from data_modules.chapter_commit_schema import FulfillmentResult

        data = self._full()
        data.pop("planned_nodes")
        with pytest.raises(ValidationError) as exc:
            FulfillmentResult.model_validate(data)
        assert "planned_nodes" in str(exc.value)

    def test_artifact_validator_accepts_missing_extra_nodes(self):
        from data_modules.artifact_validator import validate_artifact_payload

        report = validate_artifact_payload("fulfillment_result", self._full())
        assert report["ok"] is True, report["errors"]
        assert report["payload"]["extra_nodes"] == []

    def test_build_commit_payload_fills_extra_nodes(self, tmp_path):
        from data_modules.chapter_commit_service import ChapterCommitService

        _base_project(tmp_path)
        payload = ChapterCommitService(tmp_path).build_commit(
            chapter=1,
            review_result={"chapter": 1, "issues": [], "blocking_count": 0},
            fulfillment_result=self._full(),
            disambiguation_result={"pending": []},
            extraction_result={
                "accepted_events": [], "state_deltas": [], "entity_deltas": [],
            },
        )
        assert payload["outline_snapshot"]["extra_nodes"] == []
        assert payload["fulfillment_result"]["extra_nodes"] == []


# ── #41 / #42 agent 写入与主流程校验 ──────────────────────────────────
class TestIssue41WriterMustVerifyFile:
    def test_writer_prompt_requires_python_verification_before_claiming_success(self):
        text = (AGENTS_DIR / "chapter-writer-agent.md").read_text(encoding="utf-8")
        assert "st_size" in text or "is_file()" in text, (
            "chapter-writer-agent 必须用 python 校验文件真实存在/非空后才能声称成功"
        )
        assert "不得" in text and ("声称" in text or "报告成功" in text)

    def test_write_skill_verifies_and_retries_once(self):
        text = (SKILLS_DIR / "webnovel-write" / "SKILL.md").read_text(encoding="utf-8")
        assert "重试 1 次" in text or "重试一次" in text
        assert "test -s" in text
        assert "不再只凭 Agent 返回文本" in text or "不依赖 Agent 返回文本" in text


class TestIssue42ContextAgentWritesTaskSheet:
    def test_context_agent_can_edit_but_still_protects_ssot(self):
        from data_modules.tests.test_agent_v2_permissions import _rules

        rules = _rules(AGENTS_DIR / "context-agent.md")
        # 授予 edit（白名单），但对 SSOT 的 deny 必须仍在
        assert ("edit", "*", "allow") in rules
        denied = {r[1] for r in rules if r[0] == "edit" and r[2] == "deny"}
        assert "*.webnovel/state.json" in denied

    def test_context_agent_prompt_defines_task_sheet_file(self):
        text = (AGENTS_DIR / "context-agent.md").read_text(encoding="utf-8")
        assert "chapter_{NNN}_task_sheet.md" in text or "chapter_{NNN:03d}_task_sheet.md" in text
        assert ".webnovel/tmp/" in text
        assert "字节" in text, "要求回报字节数便于主流程校验"
        assert "Write" in text

    def test_write_and_batch_skills_reference_task_sheet_and_verify(self):
        for rel in ("webnovel-write", "webnovel-write-batch"):
            text = (SKILLS_DIR / rel / "SKILL.md").read_text(encoding="utf-8")
            assert "task_sheet.md" in text, rel
            assert "test -s" in text or "check-file" in text, rel


# ── #30（追加）artifacts 误报 ────────────────────────────────────────
class TestIssue30ReopenedArtifacts:
    def test_artifacts_not_persisted_is_info_and_points_to_authority(self, tmp_path):
        from data_modules.ssot_enforcer import publish_event, verify_consistency

        _base_project(tmp_path)
        for i in range(3):
            publish_event(tmp_path, "artifact_obtained",
                          {"artifact_id": f"a{i}", "name": f"遗物{i}", "owner": "hero"},
                          chapter=i + 1)
        publish_event(tmp_path, "chapter_status_changed", {"status": "committed"}, chapter=1)

        drifts = verify_consistency(tmp_path)
        artifact_drifts = [d for d in drifts if d.get("field") == "artifacts"]
        assert artifact_drifts, "应给出一条 info 说明"
        assert all(d.get("severity") == "info" for d in artifact_drifts), artifact_drifts
        entry = artifact_drifts[0]
        assert entry.get("expected_count") == 3
        assert "不视为漂移" in entry.get("detail", "")
        assert entry.get("action") == "none"
        assert not [d for d in drifts if d.get("severity") != "info" and d.get("field") == "artifacts"]
