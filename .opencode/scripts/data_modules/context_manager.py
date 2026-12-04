#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ContextManager - assemble context packs with weighted priorities.
"""
from __future__ import annotations

import json
import re
import sys
import logging
from pathlib import Path

from runtime_compat import enable_windows_utf8_stdio
from typing import Any, Dict, List, Optional

try:
    from chapter_outline_loader import (
        load_chapter_outline,
        load_chapter_plot_structure,
    )
except ImportError:  # pragma: no cover
    from scripts.chapter_outline_loader import (
        load_chapter_outline,
        load_chapter_plot_structure,
    )

from .config import get_config
from .index_manager import IndexManager, WritingChecklistScoreMeta
from .context_ranker import ContextRanker
from .prewrite_validator import PrewriteValidator
from .story_contracts import read_json_if_exists
from .story_runtime_sources import RuntimeSourceSnapshot, load_runtime_sources
from .context_sources import ContextSourcesMixin, StateUnreadableError
from .context_weights import (
    DEFAULT_TEMPLATE as CONTEXT_DEFAULT_TEMPLATE,
    TEMPLATE_WEIGHTS as CONTEXT_TEMPLATE_WEIGHTS,
    TEMPLATE_WEIGHTS_DYNAMIC_DEFAULT as CONTEXT_TEMPLATE_WEIGHTS_DYNAMIC_DEFAULT,
)
from .genre_aliases import normalize_genre_token, to_profile_key
from .genre_profile_builder import (
    build_composite_genre_hints,
    extract_genre_section,
    extract_markdown_refs,
    parse_genre_tokens,
)
from .writing_guidance_builder import (
    build_methodology_guidance_items,
    build_methodology_strategy_card,
    build_guidance_items,
    build_writing_checklist,
    is_checklist_item_completed,
)


logger = logging.getLogger(__name__)


class ContextManager(ContextSourcesMixin):
    DEFAULT_TEMPLATE = CONTEXT_DEFAULT_TEMPLATE
    TEMPLATE_WEIGHTS = CONTEXT_TEMPLATE_WEIGHTS
    TEMPLATE_WEIGHTS_DYNAMIC = CONTEXT_TEMPLATE_WEIGHTS_DYNAMIC_DEFAULT
    EXTRA_SECTIONS = {
        "story_skeleton",
        "memory",
        "author_style_patterns",
        "long_term_memory",
        "preferences",
        "alerts",
        "reader_signal",
        "genre_profile",
        "writing_guidance",
        "plot_structure",
        "user_prompts",
        "story_contract",
        "runtime_status",
        "latest_commit",
        "prewrite_validation",
        "override_hints",
    }
    SECTION_ORDER = [
        "core",
        "story_contract",
        "runtime_status",
        "latest_commit",
        "prewrite_validation",
        "scene",
        "global",
        "user_prompts",
        "reader_signal",
        "genre_profile",
        "writing_guidance",
        "override_hints",
        "plot_structure",
        "story_skeleton",
        "memory",
        "author_style_patterns",
        "long_term_memory",
        "preferences",
        "alerts",
    ]
    SUMMARY_SECTION_RE = re.compile(r"##\s*剧情摘要\s*\r?\n(.*?)(?=\r?\n##|\Z)", re.DOTALL)

    def __init__(self, config=None):
        self.config = config or get_config()
        self.index_manager = IndexManager(self.config)
        self.context_ranker = ContextRanker(self.config)

    def build_context(
        self,
        chapter: int,
        template: str | None = None,
        max_chars: Optional[int] = None,
    ) -> Dict[str, Any]:
        template = template or self.DEFAULT_TEMPLATE
        self._active_template = template
        if template not in self.TEMPLATE_WEIGHTS:
            template = self.DEFAULT_TEMPLATE
            self._active_template = template

        pack = self._build_pack(chapter)
        if getattr(self.config, "context_ranker_enabled", True):
            pack = self.context_ranker.rank_pack(pack, chapter)

        payload = self._assemble_json_payload(pack, template=template)

        # Persist runtime artifacts for post-hoc debugging
        try:
            from .story_contracts import write_json
            runtime_dir = self.config.project_root / ".webnovel" / "runtime"
            runtime_dir.mkdir(parents=True, exist_ok=True)

            write_json(runtime_dir / f"chapter-{chapter:03d}.context.json", payload)

            trace = {
                "chapter": chapter,
                "template": template,
                "stage": self._resolve_context_stage(chapter),
                "weights_used": self._resolve_template_weights(template=template, chapter=chapter),
                "sections": {
                    "included": [s for s in self.SECTION_ORDER if s in payload],
                    "excluded": [s for s in self.SECTION_ORDER if s not in payload],
                },
                "ranker": {
                    "enabled": getattr(self.config, "context_ranker_enabled", True),
                },
            }
            write_json(runtime_dir / f"chapter-{chapter:03d}.trace.json", trace)
        except Exception as exc:
            logger.warning("runtime_artifact_persistence_failed: %s", exc)

        return payload

    def _assemble_json_payload(self, pack: Dict[str, Any], template: str = DEFAULT_TEMPLATE) -> Dict[str, Any]:
        chapter = int((pack.get("meta") or {}).get("chapter") or 0)
        weights = self._resolve_template_weights(template=template, chapter=chapter)

        payload: Dict[str, Any] = {
            "meta": {
                **(pack.get("meta") or {}),
                "context_contract_version": "v3",
            },
        }

        total_budget = int(getattr(self.config, "context_section_char_budget", 0) or 0)
        applied_budgets: Dict[str, int] = {}

        for section_name in self.SECTION_ORDER:
            if section_name in pack:
                content = pack[section_name]
                weight = weights.get(section_name, 0.0)
                if weight > 0 or section_name in self.EXTRA_SECTIONS:
                    # 权重 → 字符预算。此前 weight 只当布尔用，权重表对体积零影响。
                    if total_budget > 0 and weight > 0:
                        budget = max(1, int(total_budget * weight))
                        content = self._clamp_section(content, budget)
                        applied_budgets[section_name] = budget
                    payload[section_name] = content

        if applied_budgets:
            # 可观测：预算被应用过才写，避免老产物突然多出一个键
            payload["meta"]["section_char_budgets"] = applied_budgets

        if chapter > 0:
            payload["meta"]["context_weight_stage"] = self._resolve_context_stage(chapter)

        return payload

    def filter_invalid_items(self, items: List[Dict[str, Any]], source_type: str, id_key: str) -> List[Dict[str, Any]]:
        confirmed = self.index_manager.get_invalid_ids(source_type, status="confirmed")
        pending = self.index_manager.get_invalid_ids(source_type, status="pending")
        result = []
        for item in items:
            item_id = str(item.get(id_key, ""))
            if item_id in confirmed:
                continue
            if item_id in pending:
                item = dict(item)
                item["warning"] = "pending_invalid"
            result.append(item)
        return result

    def apply_confidence_filter(self, items: List[Dict[str, Any]], min_confidence: float) -> List[Dict[str, Any]]:
        filtered: List[Dict[str, Any]] = []
        for item in items:
            conf = item.get("confidence")
            if conf is None or conf >= min_confidence:
                filtered.append(item)
        return filtered

    def _build_pack(self, chapter: int) -> Dict[str, Any]:
        state = self._load_state()
        runtime_sources = load_runtime_sources(self.config.project_root, chapter)
        use_orchestrator = bool(getattr(self.config, "context_use_memory_orchestrator", False))

        orchestrator_pack: Dict[str, Any] = {}
        if use_orchestrator:
            try:
                from .memory.orchestrator import MemoryOrchestrator

                orchestrator = MemoryOrchestrator(self.config)
                orchestrator_pack = orchestrator.build_memory_pack(chapter)
            except Exception as exc:
                logger.warning("memory_orchestrator_failed: %s", exc)

        core = {
            "chapter_outline": self._load_outline(chapter),
            "protagonist_snapshot": state.get("protagonist_state", {}),
            "recent_summaries": self._load_recent_summaries(
                chapter,
                window=self.config.context_recent_summaries_window,
            ),
            "recent_meta": self._load_recent_meta(
                state,
                chapter,
                window=self.config.context_recent_meta_window,
            ),
        }
        if use_orchestrator and orchestrator_pack:
            working_items = list(orchestrator_pack.get("working_memory") or [])
            outline_item = next((x for x in working_items if x.get("source") == "outline"), None)
            state_item = next((x for x in working_items if x.get("source") == "state_export"), None)
            summary_items = [
                {"chapter": x.get("chapter"), "summary": x.get("content")}
                for x in working_items
                if x.get("source") == "summary"
            ]
            core["chapter_outline"] = str(outline_item.get("content", "")) if outline_item else core["chapter_outline"]
            if isinstance(state_item, dict) and isinstance(state_item.get("content"), dict):
                state_export = dict(state_item.get("content") or {})
                core["protagonist_snapshot"] = state_export.get("protagonist_state", core["protagonist_snapshot"])
            if summary_items:
                core["recent_summaries"] = summary_items

        appearances = self._load_recent_appearances(
            limit=self.config.context_max_appearing_characters,
            max_chapter=chapter,
        )
        appearances = self.filter_invalid_items(
            appearances, source_type="entity", id_key="entity_id"
        )
        scene = {
            "location_context": state.get("protagonist_state", {}).get("location", {}),
            "appearing_characters": appearances,
            # 关系驱动上下文（外部实践：NovelCrafter 的 Codex relations）。
            # 只查**出场实体**的一跳关系，不做多跳扩展——两跳会让注入量指数级膨胀。
            "relationship_context": self._load_relationship_context(
                [str(item.get("entity_id") or "") for item in appearances if item.get("entity_id")],
            ),
        }
        story_contract = self._build_story_contract_from_runtime(runtime_sources)
        runtime_status = runtime_sources.to_dict()
        latest_commit = runtime_sources.latest_commit or {}

        user_prompts = self._load_user_prompts()
        global_ctx = {
            "worldview_skeleton": self._load_setting("世界观"),
            "power_system_skeleton": self._load_setting("力量体系"),
            "style_contract_ref": self._trunc(
                self._load_setting("风格契约"), self._STYLE_CONTRACT_MAX_CHARS
            ),
        }

        preferences = self._load_json_optional(self.config.webnovel_dir / "preferences.json")
        memory = self._load_json_optional(self.config.webnovel_dir / "project_memory.json")
        author_style_patterns = self._author_style_patterns(
            memory.get("patterns") if isinstance(memory, dict) else None
        )
        if author_style_patterns:
            # patterns 已由 author_style_patterns（排序截断）单独消费；
            # 其余键（如有）仍保留在 memory，避免丢失数据
            memory = {k: v for k, v in memory.items() if k != "patterns"}
        long_term_memory: Dict[str, Any] = orchestrator_pack if orchestrator_pack else {}
        # 分层记忆的**结构化统计**出口。数据本来都在 `long_term_memory` 段里，
        # 但 `stats` 只有解析 JSON 才读得到——面板/运维看不出「三层各注入几条、
        # 过滤掉多少」，而这正是判断记忆预算配比是否合理的唯一依据。
        memory_stats = dict(orchestrator_pack.get("stats") or {}) if orchestrator_pack else {}
        # 记忆冲突单独拎出来：它要进 `reader_signal`（写前警戒段），见下方赋值处。
        memory_conflicts = [
            warning for warning in (orchestrator_pack.get("warnings") or [])
            if isinstance(warning, dict) and warning.get("type") == "memory_conflict"
        ]
        story_skeleton = self._load_story_skeleton(chapter)
        alert_slice = max(0, int(self.config.context_alerts_slice))
        reader_signal = self._load_reader_signal(chapter)
        if memory_conflicts:
            # 记忆冲突属于「写之前必须知道」：同一事实存在两条矛盾记录时，
            # 模型若照其中一条写，另一条就变成读者眼里的硬伤。放进警戒段
            # 比埋在长记忆段深处更容易被注意到。
            reader_signal["memory_conflicts"] = memory_conflicts
        genre_profile = self._build_runtime_genre_profile(state, story_contract)
        writing_guidance = self._build_writing_guidance(chapter, reader_signal, genre_profile)
        plot_structure = self._load_plot_structure(chapter)
        prewrite_validation = PrewriteValidator(self.config.project_root).build(
            chapter=chapter,
            review_contract=story_contract.get("review_contract") or {},
            plot_structure=plot_structure,
            story_contract=story_contract,
        )

        meta: Dict[str, Any] = {"chapter": chapter}
        if memory_stats:
            # 只在真的有统计时写键：orchestrator 关闭时凭空补一个空 dict，
            # 会让下游误判「记忆系统跑过但没数据」。
            meta["memory_stats"] = memory_stats

        return {
            "meta": meta,
            "core": core,
            "story_contract": story_contract,
            "runtime_status": runtime_status,
            "latest_commit": latest_commit,
            "prewrite_validation": prewrite_validation,
            "scene": scene,
            "global": global_ctx,
            "user_prompts": user_prompts,
            "reader_signal": reader_signal,
            "genre_profile": genre_profile,
            "writing_guidance": writing_guidance,
            "plot_structure": plot_structure,
            "story_skeleton": story_skeleton,
            "preferences": preferences,
            "memory": memory,
            "author_style_patterns": author_style_patterns,
            "long_term_memory": long_term_memory,
            "alerts": {
                "disambiguation_warnings": (
                    [w for w in state.get("disambiguation_warnings", [])[-alert_slice:]
                     if not isinstance(w, dict) or w.get("confidence", 1.0) >= 0.7]
                    if alert_slice else []
                ),
                "disambiguation_pending": (
                    [p for p in state.get("disambiguation_pending", [])[-alert_slice:]
                     if not isinstance(p, dict) or p.get("confidence", 1.0) >= 0.7]
                    if alert_slice else []
                ),
            },
            "override_hints": self._load_override_hints(chapter),
        }

    def _build_runtime_genre_profile(
        self,
        state: Dict[str, Any],
        story_contract: Dict[str, Any],
    ) -> Dict[str, Any]:
        legacy_profile = self._load_genre_profile(state)
        if legacy_profile:
            legacy_profile = dict(legacy_profile)
            legacy_profile["mode"] = "fallback_only"

        primary_genre = str(
            (
                ((story_contract.get("master_setting") or {}).get("route") or {}).get("primary_genre")
                or ""
            )
        ).strip()
        if not primary_genre:
            return legacy_profile or {}

        runtime_profile = self._load_genre_profile({"project": {"genre": primary_genre}})
        runtime_profile = dict(runtime_profile or {})
        runtime_profile.setdefault("genre", primary_genre)
        runtime_profile.setdefault("genre_raw", primary_genre)
        runtime_profile.setdefault("genres", [primary_genre])
        runtime_profile.setdefault("secondary_genres", [])
        runtime_profile.setdefault("composite", len(runtime_profile.get("genres") or []) > 1)
        runtime_profile.setdefault("reference_hints", [])
        runtime_profile.setdefault("composite_hints", [])
        runtime_profile["mode"] = "contract_first"

        if legacy_profile:
            runtime_profile["legacy_genre"] = legacy_profile.get("genre")
            runtime_profile["legacy_genre_raw"] = legacy_profile.get("genre_raw")
            runtime_profile["legacy_genres"] = list(legacy_profile.get("genres") or [])

        return runtime_profile

    def _build_writing_guidance(
        self,
        chapter: int,
        reader_signal: Dict[str, Any],
        genre_profile: Dict[str, Any],
    ) -> Dict[str, Any]:
        if not getattr(self.config, "context_writing_guidance_enabled", True):
            return {}

        limit = max(1, int(getattr(self.config, "context_writing_guidance_max_items", 6)))
        low_score_threshold = float(
            getattr(self.config, "context_writing_guidance_low_score_threshold", 75.0)
        )

        guidance_bundle = build_guidance_items(
            chapter=chapter,
            reader_signal=reader_signal,
            genre_profile=genre_profile,
            low_score_threshold=low_score_threshold,
            hook_diversify_enabled=bool(
                getattr(self.config, "context_writing_guidance_hook_diversify", True)
            ),
        )

        guidance = list(guidance_bundle.get("guidance") or [])
        methodology_strategy: Dict[str, Any] = {}

        if self._is_methodology_enabled_for_genre(genre_profile):
            methodology_strategy = build_methodology_strategy_card(
                chapter=chapter,
                reader_signal=reader_signal,
                genre_profile=genre_profile,
                label=str(getattr(self.config, "context_methodology_label", "digital-serial-v1")),
            )
            guidance.extend(build_methodology_guidance_items(methodology_strategy))

        checklist = self._build_writing_checklist(
            chapter=chapter,
            guidance_items=guidance,
            reader_signal=reader_signal,
            genre_profile=genre_profile,
            strategy_card=methodology_strategy,
        )

        checklist_score = self._compute_writing_checklist_score(
            chapter=chapter,
            checklist=checklist,
            reader_signal=reader_signal,
        )

        if getattr(self.config, "context_writing_score_persist_enabled", True):
            self._persist_writing_checklist_score(checklist_score)

        low_ranges = guidance_bundle.get("low_ranges") or []
        hook_usage = guidance_bundle.get("hook_usage") or {}
        pattern_usage = guidance_bundle.get("pattern_usage") or {}
        genre = str(guidance_bundle.get("genre") or genre_profile.get("genre") or "").strip()

        hook_types = list(hook_usage.keys())[:3] if isinstance(hook_usage, dict) else []
        top_patterns = (
            sorted(pattern_usage, key=pattern_usage.get, reverse=True)[:3]
            if isinstance(pattern_usage, dict)
            else []
        )

        return {
            "chapter": chapter,
            "guidance_items": guidance[:limit],
            "checklist": checklist,
            "checklist_score": checklist_score,
            "methodology": methodology_strategy,
            "signals_used": {
                "has_low_score_ranges": bool(low_ranges),
                "hook_types": hook_types,
                "top_patterns": top_patterns,
                "genre": genre,
                "methodology_enabled": bool(methodology_strategy.get("enabled")),
            },
        }

    def _compute_writing_checklist_score(
        self,
        chapter: int,
        checklist: List[Dict[str, Any]],
        reader_signal: Dict[str, Any],
    ) -> Dict[str, Any]:
        total_items = len(checklist)
        required_items = 0
        completed_items = 0
        completed_required = 0
        total_weight = 0.0
        completed_weight = 0.0
        pending_labels: List[str] = []

        for item in checklist:
            if not isinstance(item, dict):
                continue
            required = bool(item.get("required"))
            weight = float(item.get("weight") or 1.0)
            total_weight += weight
            if required:
                required_items += 1

            completed = self._is_checklist_item_completed(item, reader_signal)
            if completed:
                completed_items += 1
                completed_weight += weight
                if required:
                    completed_required += 1
            else:
                pending_labels.append(str(item.get("label") or item.get("id") or "未命名项"))

        # 空清单：没有任何检查项可依据，直接 0 分。
        #
        # 此前 `total_items == 0` 时 `completion_rate` 与 `required_rate` 都取
        # 1.0，于是**什么都没检查却得 100 分**。这与第一轮修的 `fallback` 无条件
        # 完成是同一类：把「没有依据」当成「全部达成」。
        if total_items <= 0:
            completion_rate = weighted_rate = required_rate = 0.0
            score = 0.0
        else:
            completion_rate = completed_items / total_items
            weighted_rate = (completed_weight / total_weight) if total_weight > 0 else completion_rate
            if required_items > 0:
                required_rate = completed_required / required_items
                w_weighted, w_required, w_completion = 0.5, 0.3, 0.2
            else:
                # 无 required 项：把 0.3 的权重**按比例分给其余两项**，而不是
                # 白送满分。
                #
                # 此前 `required_items == 0` 时 `required_rate` 取 1.0，等于
                # 「0 个 required 项全部完成」——实测新书场景
                # （`build_writing_checklist(reader_signal={})` 产出 3 项全是
                # fallback，required_items=0）**一项未完成也能拿 30 分**，
                # 且 30% 的权重对该场景永远不起作用，新书与老书的分数不可比。
                required_rate = 0.0
                w_required = 0.0
                w_weighted, w_completion = 0.625, 0.25
            score = 100.0 * (
                w_weighted * weighted_rate
                + w_required * required_rate
                + w_completion * completion_rate
            )

        if getattr(self.config, "context_writing_score_include_reader_trend", True):
            trend_window = max(1, int(getattr(self.config, "context_writing_score_trend_window", 10)))
            trend = self.index_manager.get_writing_checklist_score_trend(last_n=trend_window)
            baseline = float(trend.get("score_avg") or 0.0)
            if baseline > 0:
                score += max(-10.0, min(10.0, (score - baseline) * 0.1))

        score = round(max(0.0, min(100.0, score)), 2)

        return {
            "chapter": chapter,
            "score": score,
            "completion_rate": round(completion_rate, 4),
            "weighted_completion_rate": round(weighted_rate, 4),
            "required_completion_rate": round(required_rate, 4),
            "total_items": total_items,
            "required_items": required_items,
            "completed_items": completed_items,
            "completed_required": completed_required,
            "total_weight": round(total_weight, 2),
            "completed_weight": round(completed_weight, 2),
            "pending_items": pending_labels,
            "trend_window": int(getattr(self.config, "context_writing_score_trend_window", 10)),
        }

    def _is_checklist_item_completed(self, item: Dict[str, Any], reader_signal: Dict[str, Any]) -> bool:
        return is_checklist_item_completed(item, reader_signal)

    def _persist_writing_checklist_score(self, checklist_score: Dict[str, Any]) -> None:
        if not checklist_score:
            return
        try:
            self.index_manager.save_writing_checklist_score(
                WritingChecklistScoreMeta(
                    chapter=int(checklist_score.get("chapter") or 0),
                    template=str(getattr(self, "_active_template", self.DEFAULT_TEMPLATE) or self.DEFAULT_TEMPLATE),
                    total_items=int(checklist_score.get("total_items") or 0),
                    required_items=int(checklist_score.get("required_items") or 0),
                    completed_items=int(checklist_score.get("completed_items") or 0),
                    completed_required=int(checklist_score.get("completed_required") or 0),
                    total_weight=float(checklist_score.get("total_weight") or 0.0),
                    completed_weight=float(checklist_score.get("completed_weight") or 0.0),
                    completion_rate=float(checklist_score.get("completion_rate") or 0.0),
                    score=float(checklist_score.get("score") or 0.0),
                    score_breakdown={
                        "weighted_completion_rate": checklist_score.get("weighted_completion_rate"),
                        "required_completion_rate": checklist_score.get("required_completion_rate"),
                        "trend_window": checklist_score.get("trend_window"),
                    },
                    pending_items=list(checklist_score.get("pending_items") or []),
                    source="context_manager",
                )
            )
        except Exception as exc:
            logger.warning("failed to persist writing checklist score: %s", exc)

    def _resolve_context_stage(self, chapter: int) -> str:
        early = max(1, int(getattr(self.config, "context_dynamic_budget_early_chapter", 30)))
        late = max(early + 1, int(getattr(self.config, "context_dynamic_budget_late_chapter", 120)))
        if chapter <= early:
            return "early"
        if chapter >= late:
            return "late"
        return "mid"

    def _resolve_template_weights(self, template: str, chapter: int) -> Dict[str, float]:
        template_key = template if template in self.TEMPLATE_WEIGHTS else self.DEFAULT_TEMPLATE
        base = dict(self.TEMPLATE_WEIGHTS.get(template_key, self.TEMPLATE_WEIGHTS[self.DEFAULT_TEMPLATE]))
        if not getattr(self.config, "context_dynamic_budget_enabled", True):
            return base

        stage = self._resolve_context_stage(chapter)
        dynamic_weights = getattr(self.config, "context_template_weights_dynamic", None)
        if not isinstance(dynamic_weights, dict):
            dynamic_weights = self.TEMPLATE_WEIGHTS_DYNAMIC

        stage_weights = dynamic_weights.get(stage, {}) if isinstance(dynamic_weights.get(stage, {}), dict) else {}
        staged = stage_weights.get(template_key)
        if isinstance(staged, dict):
            return dict(staged)

        return base

    def _parse_genre_tokens(self, genre_raw: str) -> List[str]:
        support_composite = bool(getattr(self.config, "context_genre_profile_support_composite", True))
        separators_raw = getattr(self.config, "context_genre_profile_separators", ("+", "/", "|", ","))
        separators = tuple(str(token) for token in separators_raw if str(token))
        return parse_genre_tokens(
            genre_raw,
            support_composite=support_composite,
            separators=separators,
        )

    def _normalize_genre_token(self, token: str) -> str:
        return normalize_genre_token(token)

    def _build_composite_genre_hints(self, genres: List[str], refs: List[str]) -> List[str]:
        return build_composite_genre_hints(genres, refs)

    def _build_writing_checklist(
        self,
        chapter: int,
        guidance_items: List[str],
        reader_signal: Dict[str, Any],
        genre_profile: Dict[str, Any],
        strategy_card: Dict[str, Any] | None = None,
    ) -> List[Dict[str, Any]]:
        _ = chapter
        if not getattr(self.config, "context_writing_checklist_enabled", True):
            return []

        min_items = max(1, int(getattr(self.config, "context_writing_checklist_min_items", 3)))
        max_items = max(min_items, int(getattr(self.config, "context_writing_checklist_max_items", 6)))
        default_weight = float(getattr(self.config, "context_writing_checklist_default_weight", 1.0))
        if default_weight <= 0:
            default_weight = 1.0

        return build_writing_checklist(
            guidance_items=guidance_items,
            reader_signal=reader_signal,
            genre_profile=genre_profile,
            strategy_card=strategy_card,
            min_items=min_items,
            max_items=max_items,
            default_weight=default_weight,
        )

    def _is_methodology_enabled_for_genre(self, genre_profile: Dict[str, Any]) -> bool:
        if not bool(getattr(self.config, "context_methodology_enabled", False)):
            return False

        whitelist_raw = getattr(self.config, "context_methodology_genre_whitelist", ("*",))
        if isinstance(whitelist_raw, str):
            whitelist_iter = [whitelist_raw]
        else:
            whitelist_iter = list(whitelist_raw or [])

        whitelist = {str(token).strip().lower() for token in whitelist_iter if str(token).strip()}
        if not whitelist:
            return True
        if "*" in whitelist or "all" in whitelist:
            return True

        genre = str((genre_profile or {}).get("genre") or "").strip()
        if not genre:
            return False

        profile_key = to_profile_key(genre)
        return profile_key in whitelist

    def _extract_genre_section(self, text: str, genre: str) -> str:
        return extract_genre_section(text, genre)

    def _extract_markdown_refs(self, text: str, max_items: int = 8) -> List[str]:
        return extract_markdown_refs(text, max_items=max_items)

    def _build_story_contract_from_runtime(self, runtime_sources: RuntimeSourceSnapshot) -> Dict[str, Any]:
        story_root = self.config.story_system_dir
        return {
            "master_setting": runtime_sources.contracts.get("master") or {},
            "chapter_brief": runtime_sources.contracts.get("chapter") or {},
            "volume_brief": runtime_sources.contracts.get("volume") or {},
            "review_contract": runtime_sources.contracts.get("review") or {},
            "anti_patterns": read_json_if_exists(story_root / "anti_patterns.json") or [],
        }

    def _extract_summary_excerpt(self, text: str, max_chars: int) -> str:
        if not text:
            return ""
        match = self.SUMMARY_SECTION_RE.search(text)
        excerpt = match.group(1).strip() if match else text.strip()
        if max_chars > 0 and len(excerpt) > max_chars:
            return excerpt[:max_chars].rstrip()
        return excerpt

    @classmethod
    def _importance_weight(cls, value: Any) -> float:
        """importance 归一为数值权重（越大越靠前）；兼容命名档位与数字字符串。"""
        raw = str(value if value is not None else "").strip().lower()
        if raw in cls._IMPORTANCE_NAMED_WEIGHTS:
            return cls._IMPORTANCE_NAMED_WEIGHTS[raw]
        try:
            return float(raw)
        except ValueError:
            return cls._IMPORTANCE_NAMED_WEIGHTS["medium"]

    @staticmethod
    def _trunc(text: str, limit: int) -> str:
        text = str(text or "")
        return text if len(text) <= limit else text[:limit].rstrip()

    _CLAMP_MARKER = "\n…[已按段落预算截断]"

    def _clamp_section(self, content: Any, budget: int) -> Any:
        """按字符预算裁剪一个 section，**不改变结构**（只截字符串、裁条目）。

        为什么需要：`TEMPLATE_WEIGHTS` 此前只做 `>0` 门控——权重 0.25 的段与
        0.50 的段拿到完全一样的内容，`max_chars` 零引用，全程没有任何体积限制。
        把权重换算成字符预算后，权重才真正决定"给多少位置"。

        预算单位是**字符**：本仓库没有分词依赖，`_count_chapter_words()` 同样
        以 `len()` 计；中文里字符与 token 近似线性，先控制住字符量即可。
        """
        if budget <= 0:
            return content
        if isinstance(content, str):
            if len(content) <= budget:
                return content
            return self._trunc(content, budget) + self._CLAMP_MARKER
        if isinstance(content, list):
            kept: List[Any] = []
            used = 0
            for item in content:
                size = (len(item) if isinstance(item, str)
                        else len(json.dumps(item, ensure_ascii=False, default=str)))
                if used + size > budget:
                    break
                kept.append(item)
                used += size
            return kept
        if isinstance(content, dict):
            kept_dict: Dict[str, Any] = {}
            used = 0
            for key, value in content.items():
                size = len(json.dumps(value, ensure_ascii=False, default=str))
                if used + size > budget:
                    continue
                kept_dict[key] = value
                used += size
            return kept_dict
        return content

    def _author_style_patterns(self, patterns: Optional[List[Any]]) -> List[Dict[str, Any]]:
        """project_memory.json 的 patterns 按 importance 排序取前 N 条，
        description 截断，控制注入 context 的 token 体积。

        返回 [] 表示无有效数据；调用方据此决定是否保留 patterns 在 memory 段。
        """
        if not isinstance(patterns, list):
            return []
        valid = [
            p for p in patterns
            if isinstance(p, dict) and str(p.get("description") or "").strip()
        ]
        if not valid:
            return []
        valid.sort(key=lambda p: self._importance_weight(p.get("importance")), reverse=True)
        result: List[Dict[str, Any]] = []
        for p in valid[: self._STYLE_PATTERNS_LIMIT]:
            item: Dict[str, Any] = {
                "pattern_type": str(p.get("pattern_type", "other")),
                "description": self._trunc(
                    p.get("description"), self._STYLE_PATTERN_DESC_MAX_CHARS
                ),
            }
            if p.get("source_chapter") is not None:
                item["source_chapter"] = p["source_chapter"]
            result.append(item)
        return result


def main():
    import argparse
    from .cli_output import print_success, print_error

    parser = argparse.ArgumentParser(description="Context Manager CLI")
    parser.add_argument("--project-root", type=str, help="项目根目录")
    parser.add_argument("--chapter", type=int, required=True)
    parser.add_argument("--template", type=str, default=ContextManager.DEFAULT_TEMPLATE)

    args = parser.parse_args()

    config = None
    if args.project_root:
        # 允许传入"工作区根目录"，统一解析到真正的 book project_root（必须包含 .webnovel/state.json）
        from project_locator import resolve_project_root
        from .config import DataModulesConfig

        resolved_root = resolve_project_root(args.project_root)
        config = DataModulesConfig.from_project_root(resolved_root)

    manager = ContextManager(config)
    try:
        payload = manager.build_context(
            chapter=args.chapter,
            template=args.template,
        )
        print_success(payload, message="context_built")
        try:
            manager.index_manager.log_tool_call("context_manager:build", True, chapter=args.chapter)
        except Exception as exc:
            logger.warning("failed to log successful tool call: %s", exc)
    except Exception as exc:
        print_error("CONTEXT_BUILD_FAILED", str(exc), suggestion="请检查项目结构与依赖文件")
        try:
            manager.index_manager.log_tool_call(
                "context_manager:build", False, error_code="CONTEXT_BUILD_FAILED", error_message=str(exc), chapter=args.chapter
            )
        except Exception as log_exc:
            logger.warning("failed to log failed tool call: %s", log_exc)


if __name__ == "__main__":
    import sys
    if sys.platform == "win32":
        enable_windows_utf8_stdio()
    main()
