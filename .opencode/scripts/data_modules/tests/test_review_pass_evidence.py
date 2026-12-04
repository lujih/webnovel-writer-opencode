#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""证据化 pass：维度声称「通过」时必须有可核验的正文片段。

## 为什么需要

`reviewer.md` 一直写着「每个维度必须先运行脚本取实际数值再给 pass，禁止凭感觉
PASS」，但代码从不校验——pass 完全免费。LLM-as-judge 的已知弱点正是「过度通过」
与自偏好，而且不会因为多跑几次就消失（When LLMs Agree, Are They Right?，
Rating Roulette: Self-Inconsistency in LLM-As-A-Judge Frameworks）。

## 判据（分两档，故意不对称）

| 情形 | 处置 | 理由 |
|---|---|---|
| 给了 evidence，但不是正文子串 | 合成 **medium** | 编造/概括的引文比没有证据更糟：看起来有据、却无法核验 |
| 完全没给 evidence | 合成 **low**（`require_evidence=True` 时 medium） | `reviewer.md` 的旧契约里 pass 维度没有 evidence 字段，一刀切降级会让存量输出全变噪音 |

「子串」比较**去掉所有空白**后做——reviewer 常重排换行缩进，那不算改写；
去空白后仍不匹配，才是真的概括或编造。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from data_modules.review_schema import (  # noqa: E402
    PASS_EVIDENCE_PREFIX,
    ReviewResult,
    audit_pass_evidence,
)

CHAPTER = "陈升蹲在玉米地里，指尖抵着芯片后颈的灼痕。远处传来孙柏的脚步。"


def _result() -> ReviewResult:
    return ReviewResult(chapter=1)


def _only(**dimensions) -> dict:
    """只包含指定维度——用于精确断言「某个维度」的行为。"""
    return dict(dimensions)


def _raw(**dimensions) -> dict:
    base = {key: {"status": "pass", "issues": []} for key in
            ("setting", "timeline", "continuity", "character", "logic", "rules")}
    base.update(dimensions)
    return base


class TestVerified:
    def test_exact_substring_passes(self):
        raw = _only(setting={"status": "pass", "issues": [],
                             "evidence": "陈升蹲在玉米地里"})
        result = _result()
        stats = audit_pass_evidence(result, raw, CHAPTER)
        assert stats["verified"] == ["setting"]
        assert result.issues == []

    def test_whitespace_reflow_still_counts(self):
        """重排换行/缩进不算改写——去空白后比较。"""
        raw = _only(setting={"status": "pass", "issues": [],
                             "evidence": "陈升蹲在玉米地里， 指尖抵着芯片后颈的灼痕。"})
        result = _result()
        stats = audit_pass_evidence(result, raw, CHAPTER)
        assert stats["verified"] == ["setting"]
        assert result.issues == []


class TestUnsupported:
    def test_paraphrased_evidence_is_downgraded(self):
        raw = _only(setting={"status": "pass", "issues": [],
                             "evidence": "主角在玉米地里紧张地检查芯片"})
        result = _result()
        stats = audit_pass_evidence(result, raw, CHAPTER)
        assert stats["unsupported"] == ["setting"]
        assert len(result.issues) == 1
        issue = result.issues[0]
        assert issue.severity == "medium"
        assert issue.description.startswith(PASS_EVIDENCE_PREFIX)
        assert "setting" in issue.description

    def test_fabricated_evidence_is_downgraded(self):
        raw = _only(logic={"status": "pass", "issues": [],
                           "evidence": "他拔剑斩向天空，雷鸣大作"})
        result = _result()
        stats = audit_pass_evidence(result, raw, CHAPTER)
        assert stats["unsupported"] == ["logic"]


class TestMissingEvidence:
    def test_missing_is_low_by_default(self):
        result = _result()
        stats = audit_pass_evidence(result, _raw(), CHAPTER)
        assert sorted(stats["missing"]) == ["character", "continuity", "logic", "rules", "setting", "timeline"]
        assert all(issue.severity == "low" for issue in result.issues)

    def test_require_evidence_raises_to_medium(self):
        result = _result()
        audit_pass_evidence(result, _only(timeline={"status": "pass"}), CHAPTER,
                            require_evidence=True)
        assert [issue.severity for issue in result.issues] == ["medium"]


class TestSkipped:
    def test_no_chapter_text_skips(self):
        result = _result()
        stats = audit_pass_evidence(result, _only(setting={"status": "pass",
                                                           "evidence": "任意"}), "")
        assert stats["verified"] == [] and stats["unsupported"] == []
        assert result.issues == []

    def test_no_dimensions_skips(self):
        result = _result()
        stats = audit_pass_evidence(result, {"issues": [], "summary": "ok"}, CHAPTER)
        assert stats == {"verified": [], "unsupported": [], "missing": [], "ignored": []}
        assert result.issues == []

    def test_non_pass_dimensions_are_ignored(self):
        result = _result()
        raw = {"setting": {"status": "发现2个问题", "issues": []}}
        stats = audit_pass_evidence(result, raw, CHAPTER)
        assert stats["missing"] == [] and result.issues == []

    def test_unparseable_result_is_skipped(self):
        """解析失败时不应再叠一层证据噪音。"""
        result = _result()
        result.unparseable = True
        stats = audit_pass_evidence(result, _only(setting={"status": "pass"}), CHAPTER)
        assert result.issues == []
        assert stats["missing"] == []


class TestDimensionsContainer:
    def test_accepts_nested_dimensions_key(self):
        result = _result()
        raw = {"dimensions": {"setting": {"status": "pass", "evidence": "陈升蹲在玉米地里"}}}
        stats = audit_pass_evidence(result, raw, CHAPTER)
        assert stats["verified"] == ["setting"]
