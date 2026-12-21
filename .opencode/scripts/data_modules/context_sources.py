#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""上下文数据源读取（ContextManager 的 `_load_*` 集合）。

## 为什么拆出来

`context_manager.py` 原本 1200+ 行、承担六件事：读盘、加权、裁剪、关系注入、
记忆编排、review flag 注入。其中「读盘 + 降级」这一类（17 个 `_load_*`）
与「组装 + 裁剪」没有共享状态，只是都挂在同一个类上。

## 拆分方式：mixin，纯搬移

方法仍通过 `self` 访问 `config` / `index_manager` 等属性，`ContextManager`
的公开签名一处未改，调用点零改动。**验收标准是既有测试用例零修改全绿**——
若需要改测试，说明搬移改变了行为，应当退回重做。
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




class StateUnreadableError(RuntimeError):
    """state.json 无法读取（损坏 / 权限 / 编码）。

    单独一个异常类型而不是复用 ValueError：调用方（writing_guidance_builder、
    skill 步骤、CLI）需要区分「状态文件坏了，请修复」与「代码 bug」，
    前者应原样转达给用户并附修复建议。

    与 `_load_*` 一起放在这里：它们同属「读盘 + 降级」这一类，
    拆分时若只搬方法不搬异常，损坏路径会变成 NameError。
    """


logger = logging.getLogger(__name__)


class ContextSourcesMixin:
    def _load_override_hints(self, chapter: int) -> str:
        """Load active override contract hints for the target chapter.

        Merges two sources:
          1. World rule overrides (override_contract_engine) — setting evolution
          2. Debt overrides (index.db.override_contracts) — active foreshadowing/pacing debts
        """
        lines: list[str] = []

        # Source 1: world rule overrides
        try:
            from .override_contract_engine import build_context_hints
            hints = build_context_hints(self.config.project_root, chapter, max_rules=5)
            if hints:
                lines.append(hints)
        except Exception as exc:
            logger.warning("override_hints load failed for chapter %s: %s", chapter, exc)

        # Source 2: active debt overrides (foreshadowing/pacing/reader_pull)
        try:
            debt_hints = self._load_debt_override_hints(chapter)
            if debt_hints:
                if lines:
                    lines.append("")
                lines.append(debt_hints)
        except Exception as exc:
            logger.warning("debt override_hints load failed for chapter %s: %s", chapter, exc)

        return "\n".join(lines) if lines else ""

    def _load_debt_override_hints(self, chapter: int) -> str:
        """Build context hints from active debt overrides (index.db.override_contracts)."""
        debts = self.index_manager.get_pending_overrides(before_chapter=chapter + 1)
        if not debts:
            return ""

        debt_lines = ["## 活跃追读力债务（Override Contracts）", ""]
        shown = 0
        for d in debts:
            if shown >= 3:
                break
            ctype = d.get("constraint_type", "")
            cid = d.get("constraint_id", "")
            rationale = d.get("rationale_text", "")
            due = d.get("due_chapter", 0)
            if rationale:
                debt_lines.append(f"- **{ctype}/{cid}**（偿还期限: 第{due}章）: {rationale}")
                shown += 1

        return "\n".join(debt_lines) if shown > 0 else ""

    def _load_reader_signal(self, chapter: int) -> Dict[str, Any]:
        if not getattr(self.config, "context_reader_signal_enabled", True):
            return {}

        recent_limit = max(1, int(getattr(self.config, "context_reader_signal_recent_limit", 5)))
        pattern_window = max(1, int(getattr(self.config, "context_reader_signal_window_chapters", 20)))
        review_window = max(1, int(getattr(self.config, "context_reader_signal_review_window", 5)))
        include_debt = bool(getattr(self.config, "context_reader_signal_include_debt", False))

        recent_power = self.index_manager.get_recent_reading_power(limit=recent_limit)
        pattern_stats = self.index_manager.get_pattern_usage_stats(last_n_chapters=pattern_window)
        hook_stats = self.index_manager.get_hook_type_stats(last_n_chapters=pattern_window)
        review_trend = self.index_manager.get_review_trend_stats(last_n=review_window)

        low_score_ranges: List[Dict[str, Any]] = []
        for row in review_trend.get("recent_ranges", []):
            score = row.get("overall_score")
            notes = row.get("notes", "")
            has_blocking = "blocking=" in notes and "blocking=0" not in notes
            is_low_score = isinstance(score, (int, float)) and float(score) < 75
            if is_low_score or has_blocking:
                low_score_ranges.append(
                    {
                        "start_chapter": row.get("start_chapter"),
                        "end_chapter": row.get("end_chapter"),
                        "overall_score": score if isinstance(score, (int, float)) else 0.0,
                        "notes": notes,
                    }
                )

        signal: Dict[str, Any] = {
            "recent_reading_power": recent_power,
            "pattern_usage": pattern_stats,
            "hook_type_usage": hook_stats,
            "review_trend": review_trend,
            "low_score_ranges": low_score_ranges,
            "next_chapter": chapter,
        }

        # 上章的未仲裁 review_flags（门禁分层后 LLM 语义问题不拒章、
        # 降级为 flags 留痕）——注入写前警戒段，让 context-agent 看到
        # 「上一章有未确认的 critical」，在任务书里提示写作者/审查侧复核。
        # 上限 3 条（与 debt override hints 同款 if shown >= 3: break），
        # 避免 flag 堆积挤占 token 预算。
        pending_flags = self._load_pending_review_flags(chapter)
        if pending_flags:
            signal["pending_review_flags"] = pending_flags

        if include_debt:
            signal["debt_summary"] = self.index_manager.get_debt_summary()

        return signal

    def _load_pending_review_flags(self, chapter: int, limit: int = 3) -> List[Dict[str, Any]]:
        """读上一章（chapter-1）commit JSON 里未仲裁的 review_flags。

        门禁分层（2026-10）后，LLM 报的语义 critical 不拒章、降级为
        `review_flags`（triage=None 即待仲裁）。本章写作前把上一章的待仲裁
        flag 注入 reader signal，作为警戒段——真矛盾在写下一章时仍有出口。

        只取 triage 为 None 的项（已 confirm/dismiss 的不再注入），
        最多 `limit` 条。上一章无 commit 或无 flags 时返回 []（不阻断）。
        """
        prev = chapter - 1
        if prev < 1:
            return []
        try:
            from .story_contracts import StoryContractPaths
            import json as _json

            paths = StoryContractPaths.from_project_root(self.config.project_root)
            commit_file = paths.commit_json(prev)
            if not commit_file.is_file():
                return []
            payload = _json.loads(commit_file.read_text(encoding="utf-8"))
            flags = payload.get("review_flags") or []
            pending = [
                {
                    "chapter": prev,
                    "severity": f.get("severity"),
                    "category": f.get("category"),
                    "description": f.get("description"),
                }
                for f in flags
                if isinstance(f, dict) and f.get("triage") is None
            ]
            return pending[:limit]
        except (OSError, ValueError, ImportError) as exc:
            logger.warning("读取第 %s 章 review_flags 失败: %s", prev, exc)
            return []

    def _load_genre_profile(self, state: Dict[str, Any]) -> Dict[str, Any]:
        if not getattr(self.config, "context_genre_profile_enabled", True):
            return {}

        fallback = str(getattr(self.config, "context_genre_profile_fallback", "shuangwen") or "shuangwen")
        project = state.get("project") or {}
        project_info = state.get("project_info") or {}
        genre_raw = str(project.get("genre") or project_info.get("genre") or fallback)
        genres = self._parse_genre_tokens(genre_raw)
        if not genres:
            genres = [fallback]
        max_genres = max(1, int(getattr(self.config, "context_genre_profile_max_genres", 2)))
        genres = genres[:max_genres]

        primary_genre = genres[0]
        secondary_genres = genres[1:]
        composite = len(genres) > 1
        profile_path = self.config.project_root / ".opencode" / "references" / "genre-profiles.md"
        taxonomy_path = self.config.project_root / ".opencode" / "references" / "reading-power-taxonomy.md"

        profile_text = profile_path.read_text(encoding="utf-8") if profile_path.exists() else ""
        taxonomy_text = taxonomy_path.read_text(encoding="utf-8") if taxonomy_path.exists() else ""

        profile_excerpt = self._extract_genre_section(profile_text, primary_genre)
        taxonomy_excerpt = self._extract_genre_section(taxonomy_text, primary_genre)

        secondary_profiles: List[str] = []
        secondary_taxonomies: List[str] = []
        for extra in secondary_genres:
            secondary_profiles.append(self._extract_genre_section(profile_text, extra))
            secondary_taxonomies.append(self._extract_genre_section(taxonomy_text, extra))

        refs = self._extract_markdown_refs(
            "\n".join([profile_excerpt] + secondary_profiles),
            max_items=int(getattr(self.config, "context_genre_profile_max_refs", 8)),
        )

        composite_hints = self._build_composite_genre_hints(genres, refs)

        return {
            "genre": primary_genre,
            "genre_raw": genre_raw,
            "genres": genres,
            "composite": composite,
            "secondary_genres": secondary_genres,
            "profile_excerpt": profile_excerpt,
            "taxonomy_excerpt": taxonomy_excerpt,
            "secondary_profile_excerpts": secondary_profiles,
            "secondary_taxonomy_excerpts": secondary_taxonomies,
            "reference_hints": refs,
            "composite_hints": composite_hints,
        }

    def _load_state(self) -> Dict[str, Any]:
        """读取 state.json。

        读取失败时抛**带修复指引**的 ``StateUnreadableError``，而不是裸
        ``JSONDecodeError``，也**不**静默返回 ``{}``：

        - 裸异常：用户看到的是 "Expecting property name enclosed in double
          quotes" 这种解析器术语，不知道该怎么办。同文件里的
          ``_load_outline()`` 早已采用"可读中文异常"的风格，此处对齐。
        - 返回 ``{}``：模型会在**完全没有状态**的情况下继续写作，产出自相
          矛盾的章节——比中断更糟。

        用 ``utf-8-sig`` 读：Windows 记事本 / VS Code 的「UTF-8 with BOM」
        是中文作者的默认保存格式，BOM 会让 ``json.loads`` 报
        "Unexpected UTF-8 BOM"，把合法文件误判成损坏。仓库里已有 7 处用
        ``utf-8-sig``（chapter_commit / review_pipeline / skill_runner /
        story_system_engine …）。
        """
        path = self.config.state_file
        if not path.exists():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise StateUnreadableError(
                f"无法读取 state.json（{path}）：{exc}。\n"
                f"   写作流程已阻断——在状态不可信的情况下继续写作，"
                f"会产出自相矛盾的章节。\n"
                f"   修复：确认文件是合法 JSON（常见于手工编辑或写入中断），"
                f"或从 {path.name}.bak 恢复，再运行 `ssot rebuild` 重建投影。"
            ) from exc

    def _load_outline(self, chapter: int) -> str:
        try:
            return load_chapter_outline(self.config.project_root, chapter, max_chars=1500)
        except FileNotFoundError as e:
            raise FileNotFoundError(
                f"无法加载第 {chapter} 章大纲，写作流程已阻断。{e}"
            ) from e

    def _load_plot_structure(self, chapter: int) -> Dict[str, Any]:
        return load_chapter_plot_structure(self.config.project_root, chapter)

    def _load_recent_summaries(self, chapter: int, window: int = 3) -> List[Dict[str, Any]]:
        summaries = []
        for ch in range(max(1, chapter - window), chapter):
            summary = self._load_summary_text(ch)
            if summary:
                summaries.append(summary)
        return summaries

    def _load_recent_meta(self, state: Dict[str, Any], chapter: int, window: int = 3) -> List[Dict[str, Any]]:
        meta = state.get("chapter_meta", {}) or {}
        results = []
        for ch in range(max(1, chapter - window), chapter):
            for key in (f"{ch:04d}", str(ch)):
                if key in meta:
                    results.append({"chapter": ch, **meta.get(key, {})})
                    break
        return results

    def _load_recent_appearances(
        self, limit: Optional[int] = None, max_chapter: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """最近出场实体；`max_chapter` 是**上界**。

        修复前这里没有章节上界：`appearances` 表按 `MAX(chapter)` 排序取前 N，
        于是写第 3 章时会拿到"第 20 章出场最多"的角色——**未来剧情泄漏进当前章
        上下文**（重写旧章时尤其致命）。上界取"正在写的这一章"。
        """
        appearances = self.index_manager.get_recent_appearances(
            limit=limit, max_chapter=max_chapter,
        )
        return appearances or []

    #: 关系上下文的注入上限：最多看几个出场实体、每个实体取几条关系。
    #: 两个上限都存在的原因：一跳关系不做多跳扩展，注入量才会随实体数**线性**
    #: 增长；没有上限时，一个出场 30 人的大场面会把 scene 段吃光。
    _RELATION_MAX_ENTITIES = 5
    _RELATION_PER_ENTITY = 5

    def _load_relationship_context(
        self,
        entity_ids: List[str],
        max_entities: Optional[int] = None,
        per_entity: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """把出场实体的**一跳关系**带进上下文。

        外部实践：NovelCrafter 的 Codex relations——某条目被提及时，与它链接的
        条目自动进入上下文。本项目索引层早有 `relationships` 表
        （from/to/type/chapter）与 `get_entity_relationships()`，但 `_build_pack`
        此前**完全没有消费**它：写章时只知道"谁最近出场过"，不知道"这些人之间
        是什么关系"，同一段关系于是在章节间被反复重新发明。

        约束（都是为了可控的注入量）：
        - 只查出场实体的一跳关系，不做多跳；
        - 实体数与每实体条数都有上限；
        - 按 (from, to, type) 去重——A→B 与 B→A 是两条独立记录，各自保留。
        """
        entity_limit = max_entities or self._RELATION_MAX_ENTITIES
        per_entity_limit = per_entity or self._RELATION_PER_ENTITY
        seen: set[tuple[Any, Any, Any]] = set()
        collected: List[Dict[str, Any]] = []

        for entity_id in [e for e in (entity_ids or []) if e][:entity_limit]:
            try:
                rows = self.index_manager.get_entity_relationships(entity_id)
            except Exception as exc:  # 索引层异常不该让整次上下文组装失败
                logger.warning("relationship context: 查询 %s 的关系失败: %s", entity_id, exc)
                continue
            for row in rows[:per_entity_limit]:
                key = (row.get("from_entity"), row.get("to_entity"), row.get("type"))
                if key in seen:
                    continue
                seen.add(key)
                collected.append({
                    "from": row.get("from_entity"),
                    "to": row.get("to_entity"),
                    "type": row.get("type"),
                    "description": row.get("description") or "",
                    "chapter": row.get("chapter"),
                })
        return collected

    def _load_setting(self, keyword: str) -> str:
        settings_dir = self.config.settings_dir
        candidates = [
            settings_dir / f"{keyword}.md",
        ]
        for path in candidates:
            if path.exists():
                return path.read_text(encoding="utf-8")
        # fallback: any file containing keyword
        matches = list(settings_dir.glob(f"*{keyword}*.md"))
        if matches:
            return matches[0].read_text(encoding="utf-8")
        return f"[{keyword}设定未找到]"

    def _load_user_prompts(self) -> str:
        """加载设定集/prompts/ 下的所有 .md 文件，按文件名排序拼接。"""
        prompts_dir = self.config.settings_dir / "prompts"
        if not prompts_dir.is_dir():
            return ""
        parts = []
        for f in sorted(prompts_dir.glob("*.md")):
            try:
                text = f.read_text(encoding="utf-8").strip()
                if text:
                    parts.append(f"## {f.stem}\n\n{text}")
            except Exception:
                continue  # noqa: silent - 单个参考文件读失败不应中断整段组装
        return "\n\n---\n\n".join(parts)

    def _load_summary_text(self, chapter: int, snippet_chars: Optional[int] = None) -> Optional[Dict[str, Any]]:
        summary_path = self.config.webnovel_dir / "summaries" / f"ch{chapter:04d}.md"
        if not summary_path.exists():
            return None
        text = summary_path.read_text(encoding="utf-8")
        if snippet_chars:
            summary_text = self._extract_summary_excerpt(text, snippet_chars)
        else:
            summary_text = text
        return {"chapter": chapter, "summary": summary_text}

    def _load_story_skeleton(self, chapter: int) -> List[Dict[str, Any]]:
        interval = max(1, int(self.config.context_story_skeleton_interval))
        max_samples = max(0, int(self.config.context_story_skeleton_max_samples))
        snippet_chars = int(self.config.context_story_skeleton_snippet_chars)

        if max_samples <= 0 or chapter <= interval:
            return []

        samples: List[Dict[str, Any]] = []
        cursor = chapter - interval
        while cursor >= 1 and len(samples) < max_samples:
            summary = self._load_summary_text(cursor, snippet_chars=snippet_chars)
            if summary and summary.get("summary"):
                samples.append(summary)
            cursor -= interval

        samples.reverse()
        return samples

    def _load_json_optional(self, path: Path) -> Dict[str, Any]:
        if not path.exists():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}

    # 作者文风记忆（project_memory.json patterns）与风格契约的消费上限，
    # 控制注入 context pack 的 token 体积（对齐 /webnovel-learn 的写入约定）。
    _STYLE_PATTERNS_LIMIT = 10
    _STYLE_PATTERN_DESC_MAX_CHARS = 200
    _STYLE_CONTRACT_MAX_CHARS = 2000

    _IMPORTANCE_NAMED_WEIGHTS: Dict[str, float] = {
        "critical": 5.0,
        "highest": 5.0,
        "high": 4.0,
        "medium": 3.0,
        "normal": 3.0,
        "low": 2.0,
        "lowest": 1.0,
    }
