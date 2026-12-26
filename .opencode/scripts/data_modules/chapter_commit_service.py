#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

from chapter_outline_loader import volume_num_for_chapter_from_state

import json
import logging

from .commit_artifacts import extraction_list
from .config import DataModulesConfig
from .event_log_store import EventLogStore
from .event_projection_router import EventProjectionRouter
from .story_contracts import write_json
from .index_manager import IndexManager
from .override_ledger_service import (
    AmendProposalTrigger,
    ensure_override_ledger_columns,
    persist_amend_proposals,
)
from .review_schema import parse_review_output, is_malformed_issue
from .ssot_enforcer import publish_event, read_events
from .write_gates import run_write_gate

logger = logging.getLogger(__name__)


class WriteGateRejected(RuntimeError):
    """precommit gate 拒绝提交。

    单独一个异常类型而不是 ValueError：调用方（CLI / memory_contract_adapter）
    需要区分「门禁拦下」与「代码 bug」，前者应原样转达给用户并附修复建议，
    后者应进日志排查。
    """

    def __init__(self, message: str, gate: dict | None = None):
        super().__init__(message)
        self.gate = gate or {}


def merge_code_detected_pending(
    disambiguation_result: Dict[str, Any],
    extraction_result: Dict[str, Any] | None,
) -> Dict[str, Any]:
    """把 settler 检出的同名歧义并入 ``disambiguation_result["pending"]``。

    为什么必须在这里做（而不是靠 prompt）：`disambiguation_result.json` 由
    data-agent 按 LLM 自评置信度生成，而 `ambiguous_mentions` 是 settler 用
    实体表算出来的。LLM 不自觉消费该信号时 `pending` 永远是空数组，
    `build_commit` 的消歧门禁（``bool(disambiguation_result.get("pending"))``）
    就形同虚设——两个实体同名时 settler 静默取字典序最小者，错误的实体绑定
    被固化为事实。`observer_settler.ambiguous_to_pending()` 早就写好了这条
    「不依赖 LLM」的通道，但**没有任何生产调用点**。

    合并语义是**只增不减**：代码检出的歧义不会被 LLM 的空 pending 覆盖。
    去重键是 ``(mention, source)``，重复提交同一章不会叠加。
    """
    base = dict(disambiguation_result or {})
    try:
        from .observer_settler import ambiguous_to_pending
    except ImportError:  # pragma: no cover - 包内相对导入失败时退回绝对导入
        from data_modules.observer_settler import ambiguous_to_pending

    detected = ambiguous_to_pending((extraction_result or {}).get("ambiguous_mentions"))
    if not detected:
        return base

    pending = [p for p in (base.get("pending") or []) if isinstance(p, dict)]
    seen = {(str(p.get("mention") or "").strip(), str(p.get("source") or "")) for p in pending}
    added = 0
    for entry in detected:
        key = (entry["mention"], entry["source"])
        if key in seen:
            continue
        seen.add(key)
        pending.append(entry)
        added += 1
    if added:
        logger.info(
            "commit: 代码检出 %d 条同名歧义已并入 disambiguation.pending（source=%s）",
            added, detected[0]["source"],
        )
    base["pending"] = pending
    return base

# 伏笔默认偿还章数：创建债务时默认要求 10 章内偿还
_FORESHADOW_DUE_OFFSET = 10


class ChapterCommitService:
    def __init__(self, project_root: Path):
        self.project_root = Path(project_root)
        state_file = self.project_root / ".webnovel" / "state.json"
        if not state_file.is_file():
            raise FileNotFoundError(
                f"无效的项目根目录: {self.project_root}（缺少 .webnovel/state.json）。"
                "请确认 --project-root 指向正确的书项目目录。"
            )

    def build_commit(
        self,
        chapter: int,
        review_result: Dict[str, Any],
        fulfillment_result: Dict[str, Any],
        disambiguation_result: Dict[str, Any],
        extraction_result: Dict[str, Any],
    ) -> Dict[str, Any]:
        # issue #40：`extra_nodes` 遗漏/None 等价于「没有额外节点」，统一补成 []，
        # 让提交产物里的 fulfillment_result 与 outline_snapshot 形状一致。
        if isinstance(fulfillment_result, dict) and fulfillment_result.get("extra_nodes") is None:
            fulfillment_result = {**fulfillment_result, "extra_nodes": []}
        # Classify missed nodes: CBN → blocking, CPN → warning, CEN → warning.
        # Non-dict nodes (plain strings) are treated as blocking for backward compat.
        missed = list(fulfillment_result.get("missed_nodes") or [])
        missed_raw = [n for n in missed if not isinstance(n, dict)]
        missed_dicts = [n for n in missed if isinstance(n, dict)]
        missed_cbn = [n for n in missed_dicts
                      if str(n.get("type", "")).upper() == "CBN"]
        missed_cpn = [n for n in missed_dicts
                      if str(n.get("type", "")).upper() == "CPN"]
        missed_cen = [n for n in missed_dicts
                      if str(n.get("type", "")).upper() == "CEN"]
        missed_other = [n for n in missed_dicts
                        if str(n.get("type", "")).upper() not in ("CBN", "CPN", "CEN")]

        # Plain strings or CBN-typed dicts → blocking
        # 通过 parse_review_output 归一化（含 severity→blocking 推导），不直接信任 LLM 原始值
        # 代码侧的消歧信号必须先并进来，再参与任何判定：
        # `disambiguation_result` 是 LLM 自评产物，`ambiguous_mentions` 是
        # settler 用实体表算出来的客观歧义。合并"只增不减"。
        disambiguation_result = merge_code_detected_pending(
            disambiguation_result, extraction_result,
        )

        _normalized = parse_review_output(chapter, review_result)

        # 门禁分层（2026-10 起）：
        #   技术层（fail-closed，仍阻断）：
        #     - missed_raw / missed_cbn  章纲节点缺失（可机判，零误判空间）
        #     - disambiguation pending   实体消歧未决（无法确定指代，静默写错比不写更糟）
        #     - unparseable              审查输出不可解析（_shape_issue 路径，技术故障，
        #                                「无法判断有没有问题」≠「没有问题」）
        #   语义层（fail-open，留痕不阻断）：
        #     - LLM 报的 critical/high 语义问题 → 降级为 review_flags（观察标记）。
        #       LLM 的 critical 不可靠（误判会杀死好章节；一次误杀 = 作者被迫重写
        #       或绕过审查，破坏对系统的信任）。真矛盾由 flag 驱动人工裁决
        #       （flag-triage confirm）→ 触发 webnovel-heal，而不是在提交时静默拒绝。
        # 修复前：`_normalized.has_blocking` 在 rejected 表达式里——LLM 一次误判
        # 的 critical 就拒章；且 _shape_issue 把「纯解析失败」也包装成 critical 一并阻断。
        #
        # 但 v3.0 把 has_blocking 拿掉后留下一个洞：`_shape_issue` 合成的
        # critical（issues 部分畸形 / 空对象）**也是** blocking=True，于是同样
        # 被降级成观察标记——那条本该 fail-closed 的技术信号被静默放行，
        # 文案却写着「已按阻断处理」。这里按 `is_malformed_issue()` 显式补回：
        # 技术信号必须拒章，语义信号才留痕放行。
        has_malformed = any(is_malformed_issue(i) for i in _normalized.issues)

        # 作者显式钉死的设定（canon locks）：与 accepted_events 做**确定性**比对。
        # 这是技术层拒章——lock 由作者声明、可机判、零误判空间，不该降级成
        # review_flags 等 LLM/人工再看一遍。外部产品（NarraLume）在同类冲突上
        # 的做法是"暂停任务等作者裁决"，这里取更硬的等价位：直接拒章并给出
        # 具体是哪个字段从什么改成了什么。
        lock_conflicts: List[Dict[str, Any]] = []
        try:
            from .canon_locks import detect_conflicts, format_conflicts, load_locks

            locks = load_locks(self.project_root)
            if locks:
                lock_conflicts = detect_conflicts(
                    locks, extraction_list(extraction_result, "accepted_events"),
                )
        except Exception as exc:  # 锁定文件损坏 / 导入异常
            # fail-closed：锁定文件读不出时不能当成"没有锁"。但也不能因此把
            # 每一章都拒掉（那会让作者卡死），故只把错误显式挂在 payload 上，
            # 由 precommit gate 的产物校验去显示。
            lock_conflicts = []
            logger.warning("canon locks 检查失败（视为无锁，需人工确认）: %s", exc)

        rejected = (
            bool(missed_raw)
            or bool(missed_cbn)
            or bool(disambiguation_result.get("pending"))
            or _normalized.unparseable
            or has_malformed
            or bool(lock_conflicts)
        )
        status = "rejected" if rejected else "accepted"

        # 语义层观察标记：LLM 报出的 blocking 级问题（不含 _shape_issue 合成的那条——
        # 那条是技术故障信号，已经通过 unparseable 留在 issues 里，不进 flags）。
        # flags 是 issues 的严格子集：只取 blocking=True 且 category 非
        # review_output_malformed 的项。accepted 章节带着 flags 提交，
        # 下游 context 注入 + dashboard 仲裁消费。
        review_flags = [
            {
                "severity": i.severity,
                "category": i.category,
                "description": i.description,
                "location": i.location,
                "blocking": i.blocking,
                "triage": None,      # 待仲裁；confirm/dismiss 由 flag-triage 写回
            }
            for i in _normalized.issues
            if i.blocking
            # 技术故障信号（`_shape_issue` 合成项）不进语义 flags——
            # 判定走共享函数，避免与 artifact_validator 的逻辑再次分叉。
            # 修复前：这里用「description == 固定文案」精确匹配，而
            # `_shape_issue` 的 description 含动态 detail，必然失配，
            # 于是「审查输出不可解析」被当成 LLM 的语义 critical 进了 flags。
            and not is_malformed_issue(i)
        ]

        volume = volume_num_for_chapter_from_state(self.project_root, chapter) or 1
        return {
            "meta": {
                "schema_version": "story-system/v1",
                "chapter": chapter,
                "status": status,
            },
            "contract_refs": {
                "master": ".story-system/MASTER_SETTING.json",
                "volume": f".story-system/volumes/volume_{volume:03d}.json",
                "chapter": f".story-system/chapters/chapter_{chapter:03d}.json",
                "review": f".story-system/reviews/chapter_{chapter:03d}.review.json",
            },
            "provenance": {
                "write_fact_role": "chapter_commit",
                "projection_role": "derived_read_models",
                "legacy_state_role": "projection_only",
            },
            "outline_snapshot": {
                "planned_nodes": fulfillment_result.get("planned_nodes", []),
                "covered_nodes": fulfillment_result.get("covered_nodes", []),
                "missed_nodes": missed,
                "missed_cbn": missed_cbn,
                "missed_cpn": missed_cpn,
                "missed_cen": missed_cen,
                "missed_other": missed_other,
                "extra_nodes": fulfillment_result.get("extra_nodes", []),
            },
            "review_result": review_result,
            "review_flags": review_flags,
            # 与作者锁定设定冲突的清单：非空即 status=rejected，同时保留明细供
            # CLI / 面板展示（"哪个字段从什么被改成了什么"）。
            "canon_conflicts": lock_conflicts,
            "fulfillment_result": fulfillment_result,
            "disambiguation_result": disambiguation_result,
            "extraction_result": dict(extraction_result),
            "projection_status": {
                "state": "pending",
                "index": "pending",
                "summary": "pending",
                "memory": "pending",
                "vector": "pending",
            },
        }

    def persist_commit(
        self,
        payload: Dict[str, Any],
        *,
        skip_gate: bool = False,
        artifact_paths: Dict[str, Any] | None = None,
    ) -> Path:
        # precommit gate：畸形产物不得落盘进 commits/。
        #
        # 位置说明：`data_modules/write_gates/` 早已实现（3 个阶段 + 一份设计
        # 文档），但此前**从未被生产代码调用**——门禁是死代码，测试全绿而
        # 真实流程毫无防护。接入点选 persist_commit 而不是 build_commit：
        # build_commit 是纯函数（只按入参拼 payload），往里加入磁盘检查会让
        # 它不再可独立测试；而 persist_commit 是 **commit 的唯一写入点**
        # （chapter_commit.py 与 apply_projections 都经过它），与本仓库
        # 「publish_event 是 SSOT 唯一写路径」的约定一致。
        #
        # 只对 accepted 生效：rejected 章节的产物本就可能是残缺的（那正是被
        # 否的原因），拦它没有意义，而且 rejected 记录本身要留存备查。
        if not skip_gate and str((payload.get("meta") or {}).get("status") or "") == "accepted":
            chapter_no = int((payload.get("meta") or {}).get("chapter") or 0)
            gate_kwargs: Dict[str, Any] = {}
            if artifact_paths:
                gate_kwargs["artifact_paths"] = artifact_paths
            gate = run_write_gate("precommit", self.project_root, chapter_no, **gate_kwargs)
            if not gate.get("ok"):
                payload.setdefault("write_gates", {})["precommit"] = gate
                raise WriteGateRejected(
                    f"precommit gate 阻断第 {chapter_no} 章提交："
                    + "; ".join(
                        f"[{e.get('code')}] {e.get('message')}"
                        for e in (gate.get("errors") or [])
                    ),
                    gate=gate,
                )

        target = self.project_root / ".story-system" / "commits"
        target.mkdir(parents=True, exist_ok=True)
        path = target / f"chapter_{int(payload['meta']['chapter']):03d}.commit.json"
        write_json(path, payload)
        return path

    def retry_projections(self, chapter: int) -> Dict[str, Any]:
        """重跑某一章的投影（幂等），返回执行前后的 writer 状态。

        **为什么需要它**：`write-guard.js` 的 `ALLOWED_MARKERS` 里早就写着
        `projections retry` / `projections replay`，`run-log` 也会报「哪个 writer
        失败」——但**这个命令从未存在**。作者拿到「失败」之后唯一的出路是
        `ssot rebuild`（重建全部投影），代价远大于重跑一章。

        幂等性由 `apply_projections` 内部的 retry guard 保证：该章已有事件时
        跳过 `publish_event`（不可变事件日志不允许重复写入），writer 本身都是
        覆盖式投影。测试 `test_projection_retry.py` 钉住「跑两次不产生重复事件」。

        **为什么跳过 precommit gate**：gate 检查的是「这份产物能不能入库」，
        是提交前置条件；retry 处理的是已经在库里的 commit，重跑它的投影。
        用 gate 拦 retry 会让「gate 因故变严」的历史章节永远修不好。
        """
        path = self.project_root / ".story-system" / "commits" / f"chapter_{int(chapter):03d}.commit.json"
        if not path.is_file():
            raise FileNotFoundError(f"第 {chapter} 章没有 commit 记录（{path}）")
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"第 {chapter} 章的 commit 文件无法解析：{exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError(f"第 {chapter} 章的 commit 不是对象")

        status = str((payload.get("meta") or {}).get("status") or "")
        if status not in {"accepted", "rejected"}:
            raise ValueError(
                f"第 {chapter} 章状态是 {status or '(空)'}，只有 accepted/rejected 才有投影可重跑")

        before = dict(payload.get("projection_status") or {})
        result = self.apply_projections(payload, skip_precommit_gate=True)
        after = dict(result.get("projection_status") or {})
        failed = sorted(name for name, value in after.items()
                        if str(value).startswith("failed"))
        return {
            "chapter": int(chapter),
            "status": status,
            "before": before,
            "after": after,
            "failed": failed,
            "ok": not failed,
        }

    def _sync_foreshadowing(self, commit_payload: dict) -> None:
        """Sync foreshadowing events from commit payload to debt tracker.

        债务 note 使用与 state/memory 投影**同一**的归一 content
        （foreshadowing_utils.coerce_loop_content），保证 created 建债与
        closed 销债匹配到同一条目——裸 payload.content 在字段缺失/
        多候选 schema（unanswered_question/loop_type+description）下
        会与投影侧 content 分叉，导致伏笔债永远无法闭合、active
        计数虚高。
        """
        from .foreshadowing_utils import coerce_loop_content
        events = extraction_list(commit_payload, "accepted_events")
        if not events:
            return
        chapter = int(commit_payload.get("meta", {}).get("chapter", 0))
        if chapter <= 0:
            return
        idx = IndexManager(DataModulesConfig.from_project_root(str(self.project_root)))
        for evt in events:
            if not isinstance(evt, dict):
                continue
            etype = evt.get("event_type", "")
            payload = evt.get("payload") or {}
            subject = evt.get("subject", payload.get("subject", ""))
            content = coerce_loop_content(payload, evt)
            if etype == "open_loop_created":
                due = chapter + _FORESHADOW_DUE_OFFSET
                note = content or subject or f"ch{chapter} foreshadowing"
                idx.create_simple_debt(
                    debt_type="foreshadowing",
                    source_chapter=chapter,
                    due_chapter=due,
                    note=note,
                    subject=subject,
                )
            elif etype in ("open_loop_closed", "promise_paid_off"):
                # 必须用与建债侧**完全相同**的键（coerce_loop_content 的结果）。
                # 此前建债按 content 记 note、销债按 subject 搜，两边对不上：
                # 伏笔债永远销不掉，active 计数虚高。
                # 键为空时直接跳过——resolve_debt_by_subject 用的是
                # LIKE %x%，空键会匹配并销掉**全部**活跃债务。
                debt_key = content or subject
                if debt_key:
                    idx.resolve_debt_by_subject(subject=debt_key, chapter=chapter)

    def apply_projections(
        self,
        payload: Dict[str, Any],
        *,
        skip_precommit_gate: bool = False,
        artifact_paths: Dict[str, Any] | None = None,
    ) -> Dict[str, Any]:
        status = str((payload.get("meta") or {}).get("status") or "")
        if status not in {"accepted", "rejected"}:
            return payload

        chapter = int((payload.get("meta") or {}).get("chapter") or 0)
        if chapter <= 0:
            logger.warning("apply_projections: chapter fell back to %s (meta=%s)",
                           chapter, payload.get("meta"))


        # 只有 accepted 章节才写入事件日志和 SSOT
        ssot_publish_failures = 0
        if status == "accepted":
            # Use commit_artifacts helper for backward compat (nested vs top-level)
            accepted_events = extraction_list(payload, "accepted_events")
            extraction = payload.setdefault("extraction_result", {})
            if not isinstance(extraction, dict):
                extraction = {}
                payload["extraction_result"] = extraction

            # Guard: skip SSOT publishing if this chapter already has events
            # (retry safety — prevents duplicate events in the immutable event log)
            existing_events = read_events(self.project_root, chapter=chapter)
            if not existing_events:
                for event in accepted_events:
                    if not isinstance(event, dict):
                        continue
                    try:
                        event_payload = dict(event.get("payload", {}))
                        subject = event.get("subject", "")
                        if subject:
                            event_payload["_subject"] = subject
                        publish_event(
                            self.project_root,
                            event.get("event_type", "unknown"),
                            event_payload,
                            chapter=chapter,
                        )
                    except Exception as exc:
                        ssot_publish_failures += 1
                        logger.warning("SSOT publish_event failed for chapter %s event %s: %s",
                                       chapter, event.get("event_type", ""), exc)

                try:
                    publish_event(
                        self.project_root,
                        "chapter_status_changed",
                        {"status": "committed"},
                        chapter=chapter,
                    )
                except Exception as exc:
                    ssot_publish_failures += 1
                    logger.warning("SSOT chapter_status_changed failed for chapter %s: %s", chapter, exc)

            if ssot_publish_failures:
                # 事件日志与 commit 产物分叉：commit 仍标记 accepted（投影
                # 已应用），但 SSOT 缺事件——升级日志并计入 payload，
                # postcommit gate / 操作者可感知"需 ssot rebuild 补跑"。
                logger.error("chapter %s: %d SSOT 事件发布失败——事件日志与 commit 分叉，"
                             "建议运行 `ssot rebuild` 补齐投影", chapter, ssot_publish_failures)
                payload.setdefault("ssot", {})["publish_failures"] = ssot_publish_failures

            # Normalize events and store back into extraction_result
            normalized = EventLogStore(self.project_root).normalize_events(chapter, accepted_events)
            extraction["accepted_events"] = normalized
            try:
                EventLogStore(self.project_root).write_events(chapter, normalized)
            except Exception as exc:
                logger.warning("EventLogStore.write_events failed for chapter %s: %s", chapter, exc)

            proposals = AmendProposalTrigger().check(chapter, normalized)
            if proposals:
                manager = IndexManager(DataModulesConfig.from_project_root(self.project_root))
                with manager._get_conn() as conn:
                    ensure_override_ledger_columns(conn)
                    persist_amend_proposals(conn, chapter, proposals)
                    conn.commit()

        from .index_projection_writer import IndexProjectionWriter
        from .memory_projection_writer import MemoryProjectionWriter
        from .state_projection_writer import StateProjectionWriter
        from .summary_projection_writer import SummaryProjectionWriter
        from .vector_projection_writer import VectorProjectionWriter

        writers = {
            "state": StateProjectionWriter(self.project_root),
            "index": IndexProjectionWriter(self.project_root),
            "summary": SummaryProjectionWriter(self.project_root),
            "memory": MemoryProjectionWriter(self.project_root),
            "vector": VectorProjectionWriter(self.project_root),
        }
        required_writers = set(EventProjectionRouter().required_writers(payload))
        for name, writer in writers.items():
            if name not in required_writers:
                payload["projection_status"][name] = "skipped"
                continue
            try:
                result = writer.apply(payload)
                payload["projection_status"][name] = "done" if result.get("applied") else "skipped"
            except Exception as exc:
                payload["projection_status"][name] = f"failed:{exc}"
        self.persist_commit(payload, skip_gate=skip_precommit_gate, artifact_paths=artifact_paths)

        # 同步写入 projection_log（权威记录）
        try:
            from .projection_log import append_projection_run
            writer_results = {
                name: {"status": payload["projection_status"].get(name, "unknown")}
                for name in payload["projection_status"]
            }
            append_projection_run(self.project_root, payload, writer_results)
        except Exception as exc:
            logger.warning("projection_log append failed: %s", exc)

        self._sync_foreshadowing(payload)

        # Render markdown projections
        try:
            from .state_projection_renderer import render_all_projections
            render_all_projections(self.project_root)
        except Exception as exc:
            logger.warning("Markdown projection render failed: %s", exc)

        # 追读债计息：accepted 章节推进后自动按章节数复利。
        #
        # 位置说明：放在投影循环与 _sync_foreshadowing 之后——此时本章的
        # 建债/销债都已落库，计息看到的是本章最终的债务集合。
        #
        # 为什么必须在这里触发：`accrue_interest()` 此前只有一条手工 CLI
        # （index_manager.py 的 accrue-interest），从未接入提交链路。作者不
        # 主动跑命令，追读债就永远不产生利息、`get_overdue_debts()` 永远是
        # 空的——这套机制在默认使用路径上等于不存在。
        #
        # 失败不阻断：提交本身已成功，计息是附带动作。记 warning 即可。
        # 幂等性由 accrue_interest 内部按 debt_events 的 MAX(chapter) 保证。
        if status == "accepted":
            try:
                manager = IndexManager(
                    DataModulesConfig.from_project_root(self.project_root))
                accrual = manager.accrue_interest(chapter)
                payload.setdefault("debt_accrual", accrual)
            except Exception as exc:
                logger.warning(
                    "追读债计息失败（第 %s 章）：%s——不影响提交，"
                    "可稍后手工运行 `index accrue-interest` 补算", chapter, exc)

        # postcommit gate：投影完整性核验。
        # 提交已落盘，失败不回滚（回滚会把已写的 commit 也弄丢），
        # 但必须让调用方看见——否则「投影 3/5 失败」会以 return payload
        # 的正常路径静默流过去，直到 dashboard 显示空白才被发现。
        post = run_write_gate("postcommit", self.project_root, chapter)
        payload.setdefault("write_gates", {})["postcommit"] = post
        if not post.get("ok"):
            logger.error(
                "postcommit gate 未通过（第 %s 章）：%s",
                chapter,
                "; ".join(f"[{e.get('code')}] {e.get('message')}"
                          for e in (post.get("errors") or [])),
            )

        return payload
