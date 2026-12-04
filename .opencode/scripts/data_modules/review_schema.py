#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
审查结果 schema（v6）。

替代原 checker-output-schema.md 的评分制，改为结构化问题清单。
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from security_utils import atomic_write_json
except ImportError:  # pragma: no cover
    from scripts.security_utils import atomic_write_json

VALID_SEVERITIES = {"critical", "high", "medium", "low"}

#: `_shape_issue()` 使用的固定 summary。下游用它识别"审查输出不可解析"——
#: 此时 CED 不应计算（解析失败不是一致性错误，否则趋势图出现虚假尖峰）。
#:
#: 不能用 category 判断：`review_output_malformed` 不在 VALID_CATEGORIES 里，
#: `ReviewIssue.__post_init__` 会把它降级成 `other`，`categories` 里查不到。
UNPARSEABLE_SUMMARY = "审查结果不可解析，已阻断提交。"

#: `_shape_issue()` 的合成 issue 的 category 与描述前缀——下游用它们识别
#: 「技术故障信号」而非 LLM 语义判定。category 会被 `__post_init__` 降级成
#: other（VALID_CATEGORIES 外），故靠前缀兜底。
MALFORMED_CATEGORY = "review_output_malformed"
MALFORMED_DESCRIPTION_PREFIX = "审查结果形状异常"
UNPARSEABLE_DESCRIPTION_PREFIX = "审查结果不可解析"

#: CED 加权口径用的 severity 权重。
#:
#: 为什么不用"severity 越严重值越小"的直观设计：这里是**计数权重**，
#: critical 计 4.0、low 计 1.0，所以同等字数下 4 个 low 与 1 个 critical
#: 等权。这让"少量严重问题"与"大量轻微问题"在同一坐标上可比，
#: 而 ced_blocking 单独负责"只看阻断项"的严格口径。
SEVERITY_WEIGHTS: Dict[str, float] = {
    "critical": 4.0,
    "high": 3.0,
    "medium": 2.0,
    "low": 1.0,
}

#: CED 的归一化基数：每 1 万字的一致性错误数。
#:
#: **中文口径**：`_count_chapter_words()` 用 `len(text)` 计的是**字符数**，
#: 即中文的"字数"；ConStory-Bench 的 CED 是"每万词"（英文 word count）。
#: 两者单位不同，不可直接横向比较数值，只能比较同一口径下的趋势。
CED_SCALE = 10000.0
VALID_CATEGORIES = {
    "continuity", "setting", "character", "timeline",
    "ai_flavor", "logic", "pacing", "other",
}
SCORE_CATEGORIES = (
    "continuity",
    "setting",
    "character",
    "timeline",
    "ai_flavor",
    "logic",
    "pacing",
    "other",
)
CONTENT_DIMENSIONS = {"continuity", "setting", "character", "timeline", "ai_flavor", "logic", "pacing"}
SYSTEM_DIMENSIONS = {"other"}

#: 一致性错误的**类型分类法**，对齐 ConStory-Bench（arXiv 2603.05890）的
#: 5 类 19 子类型。
#:
#: 为什么需要它：现有 CED 只有三个"总量"口径（raw / weighted / blocking），
#: 能回答「错得多不多」，回答不了「错在时间线还是设定」。外部基准的经验是
#: **错误类型分布本身是流程的指纹**——只看总量会把"世界规则崩塌"和"文风漂移"
#: 混成一个数，而两者的修复动作完全不同（前者的修复是改设定/补合同，后者是润色）。
#:
#: 命名用 snake_case 英文：落库后要跨版本比较，中文标签会随措辞变。
CONSISTENCY_TAXONOMY: Dict[str, tuple[str, ...]] = {
    "timeline_plot": (
        "absolute_time_contradiction",
        "duration_contradiction",
        "simultaneity_contradiction",
        "causeless_effect",
        "causal_logic_violation",
        "abandoned_plot_element",
    ),
    "characterization": (
        "memory_contradiction",
        "knowledge_contradiction",
        "skill_fluctuation",
        "forgotten_ability",
    ),
    "worldbuilding": (
        "core_rule_violation",
        "social_norm_violation",
        "geographical_contradiction",
    ),
    "factual_detail": (
        "appearance_mismatch",
        "nomenclature_confusion",
        "quantitative_mismatch",
    ),
    "narrative_style": (
        "perspective_confusion",
        "tone_inconsistency",
        "style_shift",
    ),
}

CONSISTENCY_SUBTYPES = frozenset(
    subtype for subtypes in CONSISTENCY_TAXONOMY.values() for subtype in subtypes
)
SUBTYPE_TO_CATEGORY: Dict[str, str] = {
    subtype: category
    for category, subtypes in CONSISTENCY_TAXONOMY.items()
    for subtype in subtypes
}

SEVERITY_PENALTIES = {
    "critical": 35.0,
    "high": 15.0,
    "medium": 6.0,
    "low": 2.0,
}


def _clamp_score(value: float) -> float:
    return round(max(0.0, min(100.0, value)), 2)


def _issue_penalty(issue: "ReviewIssue") -> float:
    return float(SEVERITY_PENALTIES.get(issue.severity, SEVERITY_PENALTIES["medium"]))


@dataclass
class ReviewIssue:
    severity: str
    category: str = "other"
    location: str = ""
    description: str = ""
    evidence: str = ""
    fix_hint: str = ""
    blocking: Optional[bool] = None
    #: 一致性错误子类型（`CONSISTENCY_SUBTYPES` 之一）。空串 = 未分类，
    #: 不算错误——模型没给就是没给，不能拿 `other` 冒充分类。
    error_type: str = ""
    #: evidence 在正文中的字符偏移（ConStory-Checker 的"证据链"要求可定位）。
    #: 两者必须同时有效且 start <= end，否则一起清空——半截偏移比没有更危险。
    evidence_start: Optional[int] = None
    evidence_end: Optional[int] = None

    def __post_init__(self):
        if self.severity not in VALID_SEVERITIES:
            self.severity = "medium"
        if self.category not in VALID_CATEGORIES:
            self.category = "other"
        # critical 强制 blocking=True，不信任 LLM 输出的 blocking 字段
        if self.severity == "critical":
            self.blocking = True
        elif self.blocking is None:
            self.blocking = False

        error_type = str(self.error_type or "").strip()
        self.error_type = error_type if error_type in CONSISTENCY_SUBTYPES else ""

        start, end = self.evidence_start, self.evidence_end
        valid_span = (
            isinstance(start, int) and not isinstance(start, bool)
            and isinstance(end, int) and not isinstance(end, bool)
            and start >= 0 and end >= start
        )
        if not valid_span:
            self.evidence_start = None
            self.evidence_end = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ReviewResult:
    chapter: int
    issues: List[ReviewIssue] = field(default_factory=list)
    summary: str = ""
    #: 审查输出是否可解析。`_shape_issue()` 会置 1 表示"载荷畸形"。
    #:
    #: 为什么要显式标记而不是靠 category/summary 推断：
    #: `review_output_malformed` 不在 VALID_CATEGORIES 里，会被
    #: `__post_init__` 降级成 `other`；`summary` 又不在 `to_metrics_dict()`
    #: 的输出里。两条间接路径都断过，故用显式字段。
    unparseable: bool = False
    #: 模型自己声明的阻断数。仅参与「取更严格一方」，不是权威值——
    #: 权威值始终是从 issues 推导的 `_derived_blocking_count`。
    declared_blocking_count: int = 0

    @property
    def issues_count(self) -> int:
        return len(self.issues)

    @property
    def _derived_blocking_count(self) -> int:
        return sum(1 for i in self.issues if i.blocking)

    @property
    def blocking_count(self) -> int:
        """阻断数 = max(从 issues 推导, 模型声明)。

        为什么要取 max：本项目已确立「不直接信任 LLM 原始值」——模型说
        `blocking_count: 0` 但列了 critical issue 时必须阻断，这个方向由
        issues 侧保证。但反方向同样要成立：模型报了 `blocking_count: 3`
        却没展开明细时，纯 issues 自算会得 0 并**放行这一章**。
        「无法判断具体问题、但已知有问题」按本仓库的 fail-closed 取向
        应当阻断，而不是当成没问题。
        """
        return max(self._derived_blocking_count, self.declared_blocking_count)

    @property
    def has_blocking(self) -> bool:
        return self.blocking_count > 0

    @property
    def severity_counts(self) -> Dict[str, int]:
        counts = {level: 0 for level in ("critical", "high", "medium", "low")}
        for issue in self.issues:
            severity = issue.severity if issue.severity in counts else "medium"
            counts[severity] += 1
        return counts

    @property
    def categories(self) -> List[str]:
        return sorted(set(i.category for i in self.issues))

    @property
    def error_type_counts(self) -> Dict[str, int]:
        """按 19 个子类型计数（未分类的不计入，不拿 other 冒充）。"""
        counts: Dict[str, int] = {}
        for issue in self.issues:
            error_type = str(issue.error_type or "")
            if error_type:
                counts[error_type] = counts.get(error_type, 0) + 1
        return dict(sorted(counts.items()))

    @property
    def error_category_counts(self) -> Dict[str, int]:
        """按 5 大类聚合（timeline_plot / characterization / worldbuilding /
        factual_detail / narrative_style）。

        存在的意义：趋势图上的总量会被"轻微文风问题多"稀释，而大类分布
        能直接指出流程该往哪修——世界规则类高就补合同，时间线类高就补时间线提取。
        """
        counts: Dict[str, int] = {}
        for error_type, n in self.error_type_counts.items():
            category = SUBTYPE_TO_CATEGORY.get(error_type)
            if category:
                counts[category] = counts.get(category, 0) + n
        return dict(sorted(counts.items()))

    @property
    def critical_issues(self) -> List[str]:
        return [
            issue.description
            for issue in self.issues
            if issue.severity == "critical" and issue.description
        ]

    def _build_dimension_scores(self) -> Dict[str, float]:
        scores = {category: 100.0 for category in SCORE_CATEGORIES}
        for issue in self.issues:
            category = issue.category if issue.category in scores else "other"
            scores[category] = _clamp_score(scores[category] - _issue_penalty(issue))
        return scores

    def _build_notes(self, categories: List[str]) -> str:
        parts: List[str] = []
        if self.summary:
            parts.append(self.summary)
        parts.append(f"issues={self.issues_count}")
        parts.append(f"blocking={self.blocking_count}")
        if categories:
            parts.append("categories=" + ",".join(categories))
        return " | ".join(parts)

    def _calculate_overall_score(self) -> float:
        dim_scores = self._build_dimension_scores()
        content_scores = {d: s for d, s in dim_scores.items() if d in CONTENT_DIMENSIONS}
        if not content_scores:
            return 0.0
        return float(round(sum(content_scores.values()) / len(content_scores)))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "chapter": self.chapter,
            "issues": [i.to_dict() for i in self.issues],
            "issues_count": self.issues_count,
            "blocking_count": self.blocking_count,
            # 两个来源分开暴露，便于诊断「为什么阻断」与「计数从哪来」
            "blocking_count_derived": self._derived_blocking_count,
            "blocking_count_declared": self.declared_blocking_count,
            "has_blocking": self.has_blocking,
            "summary": self.summary,
            # 必须随 review_result 一起流转。`build_review_artifacts()` 的
            # `review_result` 字段就是本方法的输出，而 chapter-commit 把它交给
            # `parse_review_output()` 决定 accepted/rejected。此前这里没有
            # `review_parseable`，于是「审查输出不可解析」的标记在
            # review_pipeline → chapter-commit 这一跳**整个丢失**：
            # `_shape_issue()` 的 fail-closed 结论到了提交侧变成正常通过
            # （只有 metrics/落库那一层还带着 0，两边结论相反）。
            "review_parseable": 0 if self.unparseable else 1,
        }

    def compute_ced_for(self, chapter_words: int) -> Dict[str, Any]:
        """按给定字数计算本结果的三个 CED 口径。

        只是 `compute_ced()` 的薄封装，让调用方写
        `result.compute_ced_for(words)` 而不必自己拆 issues。
        """
        ced = compute_ced(self.issues, chapter_words)
        ced.pop("chapter_words", None)      # 由调用方统一决定是否带上
        return ced

    def to_metrics_dict(self, report_file: str = "") -> Dict[str, Any]:
        categories = self.categories
        severity_counts = self.severity_counts
        return {
            "chapter": self.chapter,
            "start_chapter": self.chapter,
            "end_chapter": self.chapter,
            "overall_score": self._calculate_overall_score(),
            "dimension_scores": self._build_dimension_scores(),
            "severity_counts": severity_counts,
            "critical_issues": self.critical_issues,
            "report_file": report_file,
            "notes": self._build_notes(categories),
            "issues_count": self.issues_count,
            "blocking_count": self.blocking_count,
            "categories": categories,
            "error_type_counts": self.error_type_counts,
            "error_category_counts": self.error_category_counts,
            "review_parseable": 0 if self.unparseable else 1,
            "timestamp": datetime.now().isoformat(timespec="seconds"),
        }


def is_malformed_issue(issue: "ReviewIssue") -> bool:
    """判断某条 issue 是 `_shape_issue()` 合成的**技术故障信号**。

    这类 issue 不是 LLM 的语义判定——它代表「审查输出本身读不出来」，
    必须走 fail-closed 阻断，且**不得**被当成 `review_flags`（观察标记）。

    **为什么需要共享函数**：`artifact_validator._policy_issues` 与
    `chapter_commit_service.build_commit` 都要做这个判断。两处各写一遍时
    已经分叉过一次——前者用描述前缀、后者用精确字符串相等，而
    `_shape_issue` 的 description 是动态的（含 detail 参数），精确匹配必然
    失配，于是技术信号漏进语义 flags（E2E 抓到）。

    识别依据（三重，任一命中即技术信号）：
    - category == MALFORMED_CATEGORY（注意 `__post_init__` 会把它降级成
      `other`，故不能只靠它）
    - description 以 MALFORMED_DESCRIPTION_PREFIX（"审查结果形状异常"）开头
    - description 以 UNPARSEABLE_DESCRIPTION_PREFIX（"审查结果不可解析"）开头
    """
    if str(issue.category) == MALFORMED_CATEGORY:
        return True
    description = str(issue.description or "")
    return description.startswith(MALFORMED_DESCRIPTION_PREFIX) or \
        description.startswith(UNPARSEABLE_DESCRIPTION_PREFIX)


def compute_ced(
    issues: "List[ReviewIssue]",
    chapter_words: int,
) -> Dict[str, Any]:
    """计算三个口径的 CED（一致性错误密度）。

    口径定义（**唯一定义处**，`review_pipeline` 与文档都引用这里）：

    - ``ced_raw``       = len(issues) / chapter_words × 10000
                          每个 issue 计 1，与 ConStory-Bench 的 CED 同义
    - ``ced_weighted``  = Σ(severity 权重) / chapter_words × 10000
                          critical 4.0 / high 3.0 / medium 2.0 / low 1.0
    - ``ced_blocking``  = blocking 的 issue 数 / chapter_words × 10000

    返回 ``{"chapter_words", "ced_raw", "ced_weighted", "ced_blocking"}``。

    **返回 None 而不是 0 的情况**（关键区分）：
    - ``chapter_words <= 0`` → 取不到有效分母（章节文件缺失、空文件、
      纯 markdown 语法文件）。此时三个口径全为 None——不得除以 0，
      也不得伪造一个 0（那会被读成"这一章完美无问题"）。
    - ``issues`` 为空且分母有效 → 三个口径都是 0.0（真的没发现问题）。

    区分这两者对趋势图至关重要：不可计算的章节应该不画点，
    而不是画在 0 位上。
    """
    words = int(chapter_words or 0)
    if words <= 0:
        return {
            "chapter_words": 0,
            "ced_raw": None,
            "ced_weighted": None,
            "ced_blocking": None,
            "ced_by_category": {},
        }

    total_issues = len(issues)
    weighted = sum(SEVERITY_WEIGHTS.get(str(i.severity), 1.0) for i in issues)
    blocking = sum(1 for i in issues if i.blocking)

    # 按 5 大类拆分密度。未分类的 issue 只进总量、不进分类——
    # 把"没标类型"算进某一类，会让分类趋势图凭空多出错误。
    category_counts: Dict[str, int] = {}
    for issue in issues:
        error_type = str(getattr(issue, "error_type", "") or "")
        category = SUBTYPE_TO_CATEGORY.get(error_type)
        if category:
            category_counts[category] = category_counts.get(category, 0) + 1
    ced_by_category = {
        category: round(count / words * CED_SCALE, 4)
        for category, count in sorted(category_counts.items())
    }

    return {
        "chapter_words": words,
        "ced_raw": round(total_issues / words * CED_SCALE, 4),
        "ced_weighted": round(weighted / words * CED_SCALE, 4),
        "ced_blocking": round(blocking / words * CED_SCALE, 4),
        "ced_by_category": ced_by_category,
    }


def _shape_issue(chapter: int, detail: str) -> ReviewResult:
    """审查载荷形状异常时的 fail-closed 结果。

    形状异常意味着「无法判断这一章有没有问题」，而不是「没有问题」。旧实现把
    非 dict 元素静默 continue 掉，于是 issues 为空 ⇒ has_blocking=False、
    overall_score=100.0 ⇒ 被审查否掉的章节以满分通过身份写进 SSOT 事件日志，
    且两个闸门（review_pipeline.build_review_artifacts 与
    chapter_commit_service.build_commit）都只读这一个对象，无从发现。

    这里合成一条 critical + blocking 的问题，把判定交回人工/修复循环。
    """
    return ReviewResult(
        chapter=chapter,
        unparseable=True,
        issues=[ReviewIssue(
            severity="critical",
            category="review_output_malformed",
            description=f"审查结果形状异常，无法判定本章是否存在问题：{detail}。已按阻断处理，请人工复核。",
            blocking=True,
        )],
        summary=UNPARSEABLE_SUMMARY,
    )


#: reviewer 输出的六个维度 key（`reviewer.md` 的 JSON 契约）。
DIMENSION_KEYS = ("setting", "timeline", "continuity", "character", "logic", "rules")

#: 表示「该维度通过」的状态值。
PASS_STATUSES = frozenset({"pass", "passed", "通过", "ok"})

#: 合成项的 description 前缀——用于下游识别「这是证据审计产生的，不是模型报的」。
PASS_EVIDENCE_PREFIX = "维度声称通过但"


def _dimension_entries(raw: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """取六个维度的对象。兼容 `raw["dimensions"]` 与顶层六个 key 两种形状。"""
    if not isinstance(raw, dict):
        return {}
    container = raw.get("dimensions")
    if isinstance(container, dict):
        return {k: v for k, v in container.items() if isinstance(v, dict)}
    return {k: raw[k] for k in DIMENSION_KEYS if isinstance(raw.get(k), dict)}


def _is_pass(status: Any) -> bool:
    return str(status or "").strip().lower() in PASS_STATUSES


def _contains_evidence(chapter_text: str, evidence: str) -> bool:
    """证据是否为正文**原文**子串。

    去所有空白后比较：reviewer 常把换行/缩进重排，但那不算"改写"。
    去空白后仍不匹配，才说明它概括或编造了引文。
    """
    needle = "".join(str(evidence or "").split())
    haystack = "".join(str(chapter_text or "").split())
    if not needle or not haystack:
        return False
    return needle in haystack


def audit_pass_evidence(
    result: "ReviewResult",
    raw: Dict[str, Any],
    chapter_text: str,
    *,
    require_evidence: bool = False,
) -> Dict[str, List[str]]:
    """校验「声称 pass 的维度」是否给出了站得住的证据，并合成对应 issue。

    ## 为什么需要

    `reviewer.md` 早就写着「每个维度必须先运行脚本取实际数值再给 pass，禁止凭感觉
    PASS」，但**代码从不校验**——pass 是完全免费的。文献层面这也是 LLM-as-judge 的
    已知弱点：自偏好与"过度通过"不会因为多跑几次就消失
    （When LLMs Agree, Are They Right? / Rating Roulette）。

    ## 判据

    - **给了 evidence 但不是正文原文子串** → 合成 `medium` issue。
      编造/概括引文比不给证据更糟：它看起来有据，却无法核验。
    - **完全没给 evidence** → 默认合成 `low`（提示，不阻断）；`require_evidence=True`
      时升为 `medium`。
      默认宽松是因为 `reviewer.md` 的旧契约里 pass 维度没有 `evidence` 字段——
      一刀切降级会让存量输出全部变噪音。契约更新后再打开开关。

    ## 返回

    `{"verified": [...], "unsupported": [...], "missing": [...], "ignored": [...]}`
    供调用方记录；`skipped=True` 表示没有正文或没有维度信息，未做任何判断。
    """
    stats: Dict[str, List[str]] = {"verified": [], "unsupported": [], "missing": [], "ignored": []}
    if not chapter_text or result is None or getattr(result, "unparseable", False):
        return stats

    entries = _dimension_entries(raw)
    if not entries:
        return stats

    for name, entry in entries.items():
        if not _is_pass(entry.get("status")):
            continue
        evidence = str(entry.get("evidence") or "").strip()
        if not evidence:
            stats["missing"].append(name)
            severity = "medium" if require_evidence else "low"
            result.issues.append(ReviewIssue(
                severity=severity,
                category="other",
                location=str(name),
                description=(
                    f"{PASS_EVIDENCE_PREFIX}未给出原文证据（维度 {name}）——"
                    "「通过」需要可核验的正文片段，否则无法与「没看」区分"
                ),
                evidence="",
                fix_hint="在该维度的结论里附 evidence（逐字引用正文片段）",
            ))
            continue
        if _contains_evidence(chapter_text, evidence):
            stats["verified"].append(name)
            continue
        stats["unsupported"].append(name)
        result.issues.append(ReviewIssue(
            severity="medium",
            category="other",
            location=str(name),
            description=(
                f"{PASS_EVIDENCE_PREFIX}证据与正文不符（维度 {name}）——"
                "引文须逐字来自正文，不得概括或改写"
            ),
            evidence=evidence[:200],
            fix_hint="重新核对原文后给出逐字引用，或改为报告问题",
        ))
    return stats



#: 不比较 description：同一问题在不同采样里措辞必然有差异，
#: 按描述全等匹配等于永不聚合。
def _issue_key(issue: "ReviewIssue") -> tuple:
    return (
        str(issue.severity or "").strip().lower(),
        str(issue.error_type or "").strip() or str(issue.category or "").strip(),
        str(issue.location or "").strip(),
        str(issue.description or "").strip()[:20],
    )


def compute_review_divergence(samples: List["ReviewResult"]) -> Dict[str, Any]:
    """多次采样的**分歧度**。

    ## 为什么需要

    单次 LLM 评审的评分稳定性很差（Rating Roulette: Self-Inconsistency in
    LLM-As-A-Judge Frameworks），而「多次采样的轻度一致」也不等于正确
    （When LLMs Agree, Are They Right?）。所以不要把多次结果**平均**成
    一个看似更稳的数——那只是把不确定性藏起来。

    这里保留的是**分歧本身**：各严重度的票数分布、问题条数区间、阻断票数。
    分歧大本身就是可操作信号（该人工看一眼），而不是需要被消除的噪声。

    `N=1` 时返回的样本数就是 1，不给任何「稳定」的假象。
    """
    usable = [s for s in (samples or []) if isinstance(s, ReviewResult)]
    if not usable:
        return {"samples": 0}

    severity_votes: Dict[str, List[int]] = {level: [] for level in SEVERITY_WEIGHTS}
    counts: List[int] = []
    blocking_votes: List[int] = []
    for sample in usable:
        counts_in_sample = sample.severity_counts
        for level in severity_votes:
            severity_votes[level].append(int(counts_in_sample.get(level, 0)))
        counts.append(sample.issues_count)
        blocking_votes.append(int(sample.blocking_count))

    spread = max(counts) - min(counts) if counts else 0
    return {
        "samples": len(usable),
        "issue_counts": counts,
        "issue_count_range": [min(counts), max(counts)] if counts else [0, 0],
        "issue_count_spread": spread,
        # 各严重度在每次采样里的计数——直接给出分布，不给平均值
        "severity_votes": severity_votes,
        "blocking_votes": blocking_votes,
        # 有采样报了阻断、另一些没报，就是最需要人看的分歧
        "blocking_disagreement": len(set(blocking_votes)) > 1,
        "parseable_votes": [0 if s.unparseable else 1 for s in usable],
    }


def merge_review_samples(
    samples: List["ReviewResult"],
    *,
    min_agreement: int | None = None,
) -> "ReviewResult":
    """把多次采样合并成一份结果：**只保留多数样本都报了的 issue**。

    ## 为什么不做平均分

    把 N 次结果平均成一个分数会制造「更稳」的假象（见
    `compute_review_divergence` 的说明）。合并 issue 列表则不同：它回答的是
    「哪些问题**反复被指出**」——重复出现的更可能是真问题。

    ## 规则

    - `min_agreement` 默认 `len(samples) // 2 + 1`（N=3 → 2 票）；N=1 时就是 1 票，
      行为与单次完全一致；
    - 任一采样 `unparseable` → 整体仍标 unparseable（fail-closed，不能因为
      另几次解析成功就把「有过一次看不懂」抹掉）；
    - `declared_blocking_count` 取各采样最大值（沿用「无法判断按有问题的方向」的取向）。
    """
    usable = [s for s in (samples or []) if isinstance(s, ReviewResult)]
    if not usable:
        return ReviewResult(chapter=0)
    if len(usable) == 1:
        return usable[0]

    need = min_agreement if min_agreement is not None else (len(usable) // 2 + 1)
    need = max(1, min(int(need), len(usable)))

    votes: Dict[tuple, int] = {}
    first_seen: Dict[tuple, "ReviewIssue"] = {}
    for sample in usable:
        seen_in_sample = set()
        for issue in sample.issues:
            key = _issue_key(issue)
            if key in seen_in_sample:      # 同一样本内的重复不重复计票
                continue
            seen_in_sample.add(key)
            votes[key] = votes.get(key, 0) + 1
            first_seen.setdefault(key, issue)

    kept = [first_seen[key] for key, count in votes.items() if count >= need]
    merged = ReviewResult(
        chapter=usable[0].chapter,
        issues=kept,
        summary=usable[0].summary,
        unparseable=any(s.unparseable for s in usable),
        declared_blocking_count=max((s.declared_blocking_count for s in usable), default=0),
    )
    return merged


def parse_review_output(chapter: int, raw: Dict[str, Any]) -> ReviewResult:
    """把 reviewer 的原始 JSON 归一成 ReviewResult。

    形状异常（顶层非对象 / issues 非数组 / 元素非对象）一律 fail-closed，
    合成 critical 阻断项——「无法判断有没有问题」不等于「没有问题」。
    """
    if not isinstance(raw, dict):
        return _shape_issue(chapter, f"顶层载荷为 {type(raw).__name__}，预期为对象")

    raw_issues = raw.get("issues", [])
    if raw_issues is None:
        raw_issues = []
    if not isinstance(raw_issues, list):
        # 对象/字符串被迭代会产出键或字符，逐元素 isinstance(dict) 全部落空
        return _shape_issue(chapter, f"issues 为 {type(raw_issues).__name__}，预期为数组")

    issues = []
    malformed = 0
    empty = 0
    for item in raw_issues:
        if not isinstance(item, dict):
            malformed += 1
            continue
        # 完全空的 issue 对象：模型占了个位却说不出任何内容。
        # 与「issues 非数组」同类——都是「报了问题但无法判断」，
        # 按 fail-closed 不应放行。空对象此前被归一成
        # severity=medium / description="" 的合法 issue，于是很容易通过。
        if not any(str(item.get(k) or "").strip() for k in
                   ("severity", "description", "evidence", "fix_hint")):
            empty += 1
            continue
        issues.append(ReviewIssue(
            severity=str(item.get("severity", "medium")),
            category=str(item.get("category", "other")),
            location=str(item.get("location", "")),
            description=str(item.get("description", "")),
            evidence=str(item.get("evidence", "")),
            fix_hint=str(item.get("fix_hint", "")),
            blocking=item.get("blocking"),
            # 分类与证据偏移都由 `ReviewIssue.__post_init__` 做白名单/合法性校验：
            # 非法值一律清空，不降级成 other，也不保留半截偏移。
            error_type=str(item.get("error_type", "") or ""),
            evidence_start=item.get("evidence_start"),
            evidence_end=item.get("evidence_end"),
        ))
    if malformed:
        # 保留已解析出的有效问题（不丢信息），并补一条 critical 阻断项：
        # 无法确认被丢弃的部分里是否藏着更严重的问题。
        #
        # description 必须以 MALFORMED_DESCRIPTION_PREFIX 开头：`is_malformed_issue()`
        # 靠前缀识别技术信号，而 category 会被 `__post_init__` 降级成 `other`
        # （`review_output_malformed` 不在 VALID_CATEGORIES 里）。此前文案是
        # 「issues 数组中有 N 个…」，不匹配任何前缀 → 合成项被判成语义问题，
        # 门禁只发 warning。前半句因此不能改。
        issues.append(ReviewIssue(
            severity="critical",
            category="review_output_malformed",
            description=(f"{MALFORMED_DESCRIPTION_PREFIX}：issues 数组中有 {malformed} 个"
                         "元素不是对象，其内容未被解析。已按阻断处理，请人工复核。"),
            blocking=True,
        ))
    if empty:
        issues.append(ReviewIssue(
            severity="critical",
            category="review_output_malformed",
            description=(f"{MALFORMED_DESCRIPTION_PREFIX}：issues 数组中有 {empty} 个"
                         "元素是空对象，没有任何可判读的内容。已按阻断处理，请人工复核。"),
            blocking=True,
        ))
    # unparseable 只能由 `review_parseable` 字段（0 = 不可解析）显式声明——
    # 这是 review_pipeline._shape_issue 路径写进 metrics 的标记。
    # 不能用 `issues 里有没有 review_output_malformed` 来推：
    # ① 模型自己也可能输出该 category 的 issue（误用）；
    # ② _shape_issue 合成的 critical 是 fail-closed 技术信号，
    #    与「LLM 判了 critical」是两回事，必须靠显式字段区分。
    # 主键是 `review_parseable`（0/1，与新产物一致）；
    # 兼容布尔 `unparseable`（老产物、手工构造的 payload）。
    if "review_parseable" in raw:
        unparseable = int(raw.get("review_parseable") or 0) == 0
    else:
        unparseable = bool(raw.get("unparseable"))
    return ReviewResult(
        chapter=chapter,
        issues=issues,
        summary=str(raw.get("summary", "")),
        declared_blocking_count=_coerce_blocking_count(raw.get("blocking_count")),
        unparseable=unparseable,
    )


def _coerce_blocking_count(value: Any) -> int:
    """把模型声明的 blocking_count 归一成非负整数。

    模型常把它写成字符串（`"3"`）或浮点（`3.7`），负数与垃圾值都按 0 处理
    （「-1 个阻断」没有意义，不该反而增加阻断数）。
    """
    if value is None or isinstance(value, bool):
        return 0
    try:
        count = int(float(value))
    except (TypeError, ValueError):
        return 0
    return max(0, count)


def _read_json_if_exists(path: Path) -> Any | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Bad JSON in {path}") from exc


def _write_json(path: Path, payload: Any) -> None:
    atomic_write_json(path, payload, backup=True)


def append_ai_flavor_anti_patterns(project_root: str | Path, result: ReviewResult) -> int:
    root = Path(project_root).expanduser().resolve()
    path = root / ".story-system" / "anti_patterns.json"
    existing = _read_json_if_exists(path) or []
    if not isinstance(existing, list):
        existing = []

    seen_texts = {str(item.get("text") or "").strip() for item in existing if isinstance(item, dict)}
    additions: List[Dict[str, Any]] = []
    for index, issue in enumerate(result.issues, start=1):
        if issue.category != "ai_flavor" or issue.severity not in {"medium", "high", "critical"}:
            continue
        text = (issue.evidence or issue.description or "").strip()[:200]
        if not text or text in seen_texts:
            continue
        seen_texts.add(text)
        additions.append(
            {
                "text": text,
                "source_table": "review_extracted",
                "source_id": f"ch{int(result.chapter):04d}_issue_{index}",
                "category": issue.category,
                "added_at": datetime.now().isoformat(timespec="seconds"),
            }
        )

    if additions:
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_json(path, [*existing, *additions])
    return len(additions)
