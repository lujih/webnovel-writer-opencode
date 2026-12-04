#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多采样评审：分歧度与多数合并（默认 N=1，行为不变）。

## 为什么不做「平均分」

单次 LLM 评审的评分稳定性很差（Rating Roulette: Self-Inconsistency in
LLM-As-A-Judge Frameworks），而「多次采样轻度一致」也不等于正确
（When LLMs Agree, Are They Right?）。把 N 次结果平均成一个分数只会制造
「更稳」的假象，把不确定性藏起来。

所以这里保留两样东西：

- `compute_review_divergence()`：**分歧本身**（各严重度票数、条数区间、阻断票）
- `merge_review_samples()`：只保留**多数样本都报了的** issue——重复出现的更可能是真问题

## 默认关闭

`review_samples` 默认 1：单次行为与本次改动之前完全一致（`merge` 直接返回原结果，
`divergence.samples == 1`）。要开启由作者显式配置——审查成本会线性上升。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from data_modules.review_schema import (  # noqa: E402
    ReviewIssue,
    ReviewResult,
    compute_review_divergence,
    merge_review_samples,
)


def _issue(severity="medium", *, location="s1", description="问题", error_type=""):
    return ReviewIssue(
        severity=severity, category="other", location=location,
        description=description, evidence="原文", error_type=error_type,
    )


def _result(*issues, chapter=1, unparseable=False, declared=0):
    return ReviewResult(chapter=chapter, issues=list(issues),
                        unparseable=unparseable, declared_blocking_count=declared)


class TestSingleSampleUnchanged:
    def test_merge_returns_input_when_one_sample(self):
        one = _result(_issue("high"))
        assert merge_review_samples([one]) is one

    def test_divergence_reports_one_sample(self):
        stats = compute_review_divergence([_result(_issue("high"))])
        assert stats["samples"] == 1
        assert stats["issue_count_spread"] == 0
        assert stats["blocking_disagreement"] is False


class TestDivergence:
    def test_reports_counts_and_spread(self):
        a = _result(_issue("high"), _issue("medium"))
        b = _result(_issue("high"))
        stats = compute_review_divergence([a, b])
        assert stats["issue_counts"] == [2, 1]
        assert stats["issue_count_range"] == [1, 2]
        assert stats["issue_count_spread"] == 1
        assert stats["severity_votes"]["high"] == [1, 1]
        assert stats["severity_votes"]["medium"] == [1, 0]

    def test_blocking_disagreement_is_flagged(self):
        blocking = _result(_issue("critical"), declared=1)
        quiet = _result()
        stats = compute_review_divergence([blocking, quiet])
        assert stats["blocking_votes"] == [1, 0]
        assert stats["blocking_disagreement"] is True

    def test_empty_samples(self):
        assert compute_review_divergence([]) == {"samples": 0}


class TestMerge:
    def test_keeps_issue_reported_by_majority(self):
        same = _issue("high", location="a", description="设定冲突")
        s1 = _result(same)
        s2 = _result(_issue("high", location="a", description="设定冲突"))
        s3 = _result()
        merged = merge_review_samples([s1, s2, s3])
        assert len(merged.issues) == 1
        assert merged.issues[0].location == "a"

    def test_drops_single_vote_issue(self):
        """N=3 时只有 1 票的问题不进合并结果（可能是某次采样的幻觉）。"""
        only_once = _issue("medium", location="b", description="偶发")
        merged = merge_review_samples([
            _result(only_once),
            _result(),
            _result(),
        ])
        assert merged.issues == []

    def test_min_agreement_override(self):
        one = _issue("low", location="c", description="小问题")
        merged = merge_review_samples([_result(one), _result(), _result()],
                                      min_agreement=1)
        assert len(merged.issues) == 1

    def test_duplicate_within_one_sample_counts_once(self):
        dup = _issue("high", location="d", description="重复")
        merged = merge_review_samples([
            _result(dup, _issue("high", location="d", description="重复")),
            _result(),
            _result(),
        ])
        assert merged.issues == []

    def test_unparseable_any_sample_wins(self):
        merged = merge_review_samples([
            _result(unparseable=True),
            _result(_issue("high")),
            _result(_issue("high")),
        ])
        assert merged.unparseable is True

    def test_declared_blocking_takes_max(self):
        merged = merge_review_samples([
            _result(declared=0), _result(declared=2), _result(declared=1),
        ])
        assert merged.declared_blocking_count == 2

    def test_empty_returns_empty_result(self):
        merged = merge_review_samples([])
        assert merged.chapter == 0 and merged.issues == []


class TestConfigSwitch:
    """`review_samples` 默认 1：不配置就是单次，行为与改动前完全一致。"""

    def test_default_is_one(self):
        from data_modules.config import DataModulesConfig

        assert DataModulesConfig().review_samples == 1

    def test_env_override(self, monkeypatch):
        from data_modules.config import DataModulesConfig

        monkeypatch.setenv("WEBNOVEL_REVIEW_SAMPLES", "3")
        assert DataModulesConfig().review_samples == 3

    @pytest.mark.parametrize("raw", ["0", "-2", "abc", ""])
    def test_invalid_env_falls_back_to_one(self, monkeypatch, raw):
        from data_modules.config import DataModulesConfig

        monkeypatch.setenv("WEBNOVEL_REVIEW_SAMPLES", raw)
        assert DataModulesConfig().review_samples == 1
