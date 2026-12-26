"""Single Source of Truth enforcer — all state mutations go through the event log.

Industry reference: Event Sourcing + CQRS (EventStoreDB, Axon Framework).

Architectural guarantee:
  .story-system/events/*.event.json  ←  append-only TRUTH (event log)
  state.json / index.db              ←  materialized VIEW (projection, rebuildable)

Every state mutation MUST:
  1. Write event to event log first (immutable)
  2. Apply to projection (state.json + index.db)
  3. Projection can be rebuilt from event log at any time

Consistency check:
  ssot verify --project-root <PATH>  →  compares projection vs event log, reports drift
  ssot rebuild --project-root <PATH> →  rebuilds all projections from event log
"""

from __future__ import annotations

import copy
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

try:
    from filelock import FileLock
except (ImportError, OSError):  # pragma: no cover
    FileLock = None  # type: ignore[assignment]

from .event_upcaster import upcast
from .entity_index_utils import ENTITY_TYPES

logger = logging.getLogger(__name__)


class StateCorruptionError(RuntimeError):
    """既有 state.json 存在但读不出来 —— rebuild 必须中止。

    修复前：`rebuild_projections` 把解析失败降级成一条 warning，然后照常
    ``atomic_write_json(state_path, state, backup=True)``：
      - `_NON_EVENT_FIELDS` 里 10 个非事件字段（project_info / chapter_meta /
        review_checkpoints / world_settings / strand_tracker /
        disambiguation_*）全部丢失；
      - 备份逻辑把这份**损坏的** state.json 拷成 .bak，回滚通道一并销毁。

    事件日志可推进的字段能以重建结果为准，但「解析不出来」时我们无法判断
    要保留什么，只能 fail-closed：让操作者先修好文件（或显式删掉它）。
    """


# ── Event log ────────────────────────────────────────────────────────

_EVENT_LOG_DIR = ".story-system/events"


def _event_log_dir(project_root: Path) -> Path:
    return project_root / _EVENT_LOG_DIR


def _event_log_lock_path(log_dir: Path) -> Path:
    return log_dir / ".events.lock"


def _cleanup_orphan_tmp(log_dir: Path) -> None:
    """清理崩溃遗留的 .tmp.* 事件临时文件（publish 到 replace 窗口被杀）。

    这些文件不被 _next_event_seq 感知（glob 只匹配 *.event.json）；
    若下次 publish 重算出同一 seq 会写新 .tmp 并 replace 成同名事件文件，
    造成 seq 复用 + 两条逻辑事件争抢同一编号。这里在持锁后统一清理。
    """
    if not log_dir.is_dir():
        return
    for tmp in log_dir.glob(".tmp.*"):
        if tmp.is_file():
            try:
                tmp.unlink()
            except OSError:
                pass


def _event_seq_of(path: Path) -> Optional[int]:
    """Extract the numeric sequence from `NNNNNN.event.json`, or None."""
    try:
        return int(path.stem.split(".")[0])
    except ValueError:
        return None


def _event_paths_in_seq_order(log_dir: Path) -> list[Path]:
    """List event files ordered by **numeric** sequence, not by filename.

    事件文件名是 `%06d.event.json`，补齐到 6 位。`sorted()` 是**字典序**，
    因此序号一旦超过 6 位（第 100 万条）就与数值序不一致：

        字典序:   "1000000.event.json"  <  "999999.event.json"
        数值序:   999999  <  1000000

    这不只是"顺序不对"：`_next_event_seq()` 用 `existing[-1]` 取最大序号，
    字典序下 `[-1]` 会是 "999999"，`+1` 得到 1000000 —— **正好是已经存在的
    那个文件名**，`os.replace()` 会静默覆盖掉一条真实事件（append-only 日志
    被改成可丢事件的日志）。同理 `read_events()` 的重放顺序也会错乱。

    改用数值序后，6 位以内行为与原先完全一致（文件名等宽，字典序 == 数值序），
    超出 6 位也正确。无法解析的文件名排在最后（保持"坏文件不影响正常序号
    推进"的既有语义）。
    """
    paths = list(log_dir.glob("*.event.json"))
    return sorted(paths, key=lambda p: (
        _event_seq_of(p) is None,
        _event_seq_of(p) if _event_seq_of(p) is not None else 0,
        p.name,
    ))


def _next_event_seq(log_dir: Path) -> int:
    """Return the next sequence number for the event log."""
    if not log_dir.is_dir():
        return 1
    existing = _event_paths_in_seq_order(log_dir)
    if not existing:
        return 1
    for path in reversed(existing):
        seq = _event_seq_of(path)
        if seq is not None:
            return seq + 1
    # 全是无法解析的文件名：退回按条数推进（保持既有行为）
    return len(existing) + 1


def publish_event(project_root: Path, event_type: str, payload: dict,
                  chapter: int = 0) -> Path:
    """Append an event to the immutable event log. Returns path to event file.

    This is the ONLY write path for state-changing operations.
    SQLite mirroring is handled by EventLogStore for story content events;
    SSOT-specific meta events (chapter_status_changed, override_rule_added, etc.)
    exist only in the JSON event log and are consumed by rebuild_state_json.

    Concurrency: the whole compute-seq → write tmp → os.replace sequence runs
    under a directory-level file lock (``.events.lock``), so two parallel
    publishers (e.g. batch orchestrate workers) cannot claim the same seq and
    silently clobber each other's event file.  The lock also serializes
    cleanup of crash-orphan ``.tmp.*`` files (tmp written but never replaced).

    event_type examples:
      chapter_status_changed, entity_created, entity_updated,
      override_rule_added, override_rule_superseded,
      open_loop_created, open_loop_closed,
      checkpoint_reached, projection_rebuilt
    """
    log_dir = _event_log_dir(project_root)
    log_dir.mkdir(parents=True, exist_ok=True)

    if FileLock is not None:
        _lock = FileLock(str(_event_log_lock_path(log_dir)), timeout=15)
        _lock.acquire()
    else:  # pragma: no cover - filelock is a required runtime dep
        _lock = None

    try:
        _cleanup_orphan_tmp(log_dir)
        seq = _next_event_seq(log_dir)
        event_id = f"evt_{chapter}_{event_type}_{seq}"
        subject = payload.get("_subject", "")
        event = {
            "seq": seq,
            "event_id": event_id,
            "event_type": event_type,
            "chapter": chapter,
            "subject": subject,
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "payload": payload,
        }

        event_path = log_dir / f"{seq:06d}.event.json"
        # Atomic write: temp file → rename
        tmp = log_dir / f".tmp.{seq:06d}.{os.getpid()}"
        tmp.write_text(json.dumps(event, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(str(tmp), str(event_path))
        return event_path
    finally:
        if _lock is not None:
            _lock.release()


def read_events(project_root: Path,
                event_type: Optional[str] = None,
                chapter: Optional[int] = None,
                after_seq: int = 0) -> list[dict]:
    """Read events from the log, optionally filtered.

    Corrupt / half-written event files are skipped but **logged** (via
    ``logger.error`` per file + a summary ``logger.warning`` when any were
    skipped) instead of vanishing silently: an operator rebuilding after a
    crash must see which events were dropped.
    """
    log_dir = _event_log_dir(project_root)
    if not log_dir.is_dir():
        return []

    events = []
    skipped = 0
    # 数值序（不是字典序）：重放顺序必须与事件发生顺序一致，
    # 详见 _event_paths_in_seq_order() 的说明。
    for path in _event_paths_in_seq_order(log_dir):
        seq = _event_seq_of(path)
        if seq is None:
            logger.error("ssot: 事件文件名无法解析，跳过: %s", path.name)
            skipped += 1
            continue
        if seq <= after_seq:
            continue
        try:
            event = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.error("ssot: 事件文件读取/解析失败，跳过: %s (%s) — "
                         "可能为崩溃遗留的半写文件", path.name, exc)
            skipped += 1
            continue
        if event_type and event.get("event_type") != event_type:
            continue
        if chapter is not None and event.get("chapter") != chapter:
            continue
        # 加载层升级：ssot 有自己的读事件路径（不经过 EventLogStore），
        # 所以 upcast 必须在这里也调用一次，否则 verify/rebuild 看到的
        # 是原始版本，而 changes/audit 看到的是升级后的版本——两条路分叉。
        events.append(upcast(event))
    if skipped:
        logger.warning("ssot: read_events 跳过 %d 个事件文件（详见上方 error 日志）", skipped)
    return events


# ── Projection rebuild ───────────────────────────────────────────────


#: `rebuild_state_json` 能重放的事件类型全集。
#:
#: 与下方 `if/elif etype == ...` 链必须保持一致——由
#: `test_ssot_unknown_events.py::TestKnownTypeRegistryMatchesDispatch` 钉住
#: （它会解析源码里的 elif 分支与这个集合比对）。
#:
#: 为什么要单独列出：事件日志是 append-only 且跨版本累积的，重放器不认识
#: 某类型时「不认识」不等于「没有效果」。此前没有 else 分支，未知类型被
#: 静默 pass——用户拿 rebuild 做灾难恢复会得到看起来完整、实则缺数据的
#: 状态。有了这个集合，未知类型可以被如实上报。
KNOWN_EVENT_TYPES: frozenset[str] = frozenset({
    "chapter_status_changed",
    "chapter_deleted",
    "entity_created",
    "entity_updated",
    "character_state_changed",
    "power_breakthrough",
    "relationship_changed",
    "artifact_obtained",
    "world_rule_revealed",
    "world_rule_broken",
    "promise_created",
    "promise_paid_off",
    "override_rule_added",
    "override_rule_superseded",
    "open_loop_created",
    "open_loop_closed",
})


#: 已知但**没有状态效果**的事件类型（用于标记 / 审计）。
#:
#: 与 `KNOWN_EVENT_TYPES` 分开放，因为它们不需要（也不该有）重放分支：
#: 混进去会让「注册了的类型都能重放」这条一致性检查失去意义。
#: 它们仍然必须被认作「已知」，否则会被当成未知事件上报。
#:
#: `projection_rebuilt`：由 `rebuild_projections()` 自己发布。若不登记，
#: 每次 rebuild 都会把上一次自己写的这条事件报成未知。
EVENT_TYPES_WITHOUT_STATE_EFFECT: frozenset[str] = frozenset({
    "projection_rebuilt",
})

#: 重放器认识的全部事件类型（含无状态效果的标记类）。
RECOGNIZED_EVENT_TYPES: frozenset[str] = (
    KNOWN_EVENT_TYPES | EVENT_TYPES_WITHOUT_STATE_EFFECT
)


def rebuild_state_json(project_root: Path,
                       events: Optional[list[dict]] = None) -> dict:
    """Rebuild state.json as a materialized view from the event log.

    This is deterministic: replaying the same events always produces the same state.
    Accepts pre-loaded events to avoid redundant I/O.

    Handles all StoryEvent types (10) plus SSOT-specific events:
      character_state_changed, relationship_changed, world_rule_revealed,
      world_rule_broken, power_breakthrough, artifact_obtained,
      promise_created, promise_paid_off, open_loop_created, open_loop_closed,
      chapter_status_changed, entity_created, entity_updated,
      chapter_deleted, override_rule_added, override_rule_superseded.

    **未知事件类型不会被静默丢弃**：它们被收集进
    ``state["_unknown_events"]``（含 event_id / event_type / chapter /
    payload），由 `rebuild_projections()` 与 `verify_consistency()` 上报。
    理由：事件日志是 append-only 且跨版本累积的，重放器不认识某类型时
    「不认识」不等于「没有效果」——静默丢弃会让用户拿 rebuild 做灾难恢复
    时得到一个看起来完整、实则缺数据的状态。
    """
    if events is None:
        events = read_events(project_root)
    state = _empty_state()
    unknown_events: list[dict] = []

    for evt in events:
        etype = evt["event_type"]
        payload = evt.get("payload") or {}
        ch = str(evt["chapter"])
        subject = payload.get("_subject", "")

        if etype not in RECOGNIZED_EVENT_TYPES:
            # 不认识的类型：如实留痕，不猜测它的效果。
            # 保留足够定位的信息，便于用户判断是否需要升级 / 手工补投影。
            unknown_events.append({
                "event_id": evt.get("event_id", ""),
                "event_type": etype,
                "chapter": evt.get("chapter", 0),
                "seq": evt.get("seq"),
                "subject": subject,
                "payload": payload,
            })
            continue

        if etype == "chapter_status_changed":
            # 与 StateProjectionWriter 增量路径保持同一值形状（字符串），
            # 保证 rebuild 后 doctor / _project_total_words 等按
            # `v == "chapter_committed"` 比较的消费者仍可用。
            # 事件日志 payload.status 取归一后的字符串；无 status 键时
            # 默认视为 committed（与增量 writer 同语义）。
            raw_status = payload.get("status")
            status = (str(raw_status).strip() or "committed") if raw_status else "committed"
            # 事件日志写的是归一 status（"committed"），state 侧存的是
            # 带前缀字符串（"chapter_committed"）。verify 比较时统一归一。
            cs = state.setdefault("progress", {}).setdefault("chapter_status", {})
            cs[ch] = status if status.startswith("chapter_") else f"chapter_{status}"
            # 事件序单独维护在 progress.chapter_status_seq，
            # 不污染 chapter_status 的值形状。
            seqs = state["progress"].setdefault("chapter_status_seq", {})
            seqs[ch] = evt["seq"]
            if status in ("committed", "chapter_committed"):
                state["progress"]["current_chapter"] = evt["chapter"]
                state["progress"]["last_updated"] = evt["timestamp"]

        elif etype == "chapter_deleted":
            progress = state.setdefault("progress", {})
            cs = progress.setdefault("chapter_status", {})
            seqs = progress.get("chapter_status_seq", {})
            for c in payload.get("chapters", []):
                cs.pop(str(c), None)
                seqs.pop(str(c), None)
            # 删掉的若是当前章，current_chapter 会继续指向一个已不存在的章节。
            # chapter_status_changed 只在提交时推进 current_chapter、从不回退，
            # 因此删除后必须重算，否则状态面板会显示一个已被删掉的章号。
            remaining = [
                int(k) for k, v in cs.items()
                if str(v).replace("chapter_", "") == "committed"
            ]
            progress["current_chapter"] = max(remaining) if remaining else 0

        elif etype == "entity_created":
            eid = payload.get("entity_id", subject)
            if eid:
                _put_entity(state, eid, {
                    "entity_type": payload.get("entity_type", "unknown"),
                    "name": payload.get("entity_name", payload.get("name", eid)),
                    "first_seen_chapter": evt["chapter"],
                })

        elif etype == "entity_updated":
            eid = payload.get("entity_id", subject)
            ent = _get_entity(state, eid) if eid else None
            if ent is not None:
                for key in ("name", "entity_type", "tier"):
                    if key in payload:
                        ent[key] = payload[key]

        elif etype == "character_state_changed":
            eid = payload.get("entity_id", subject)
            field = payload.get("field", "")
            new_val = payload.get("new") if "new" in payload else payload.get("new_value")
            if eid and field and new_val is not None:
                ent = _put_entity(state, eid, {
                    "entity_type": payload.get("entity_type", "unknown"),
                    "name": payload.get("entity_name", eid),
                    "first_seen_chapter": evt["chapter"],
                })
                ent.setdefault("current_state", {})[field] = new_val
                # Sync to protagonist_state if applicable.
                # 注：回放从 _empty_state() 起步，protagonist_state 恒为 {}，
                # 故此分支目前不可达（protagonist_state 实际由
                # StateProjectionWriter 维护，rebuild 时按 _DICT_MERGE_FIELDS
                # 原样保留）。保留它是为了形状正确：一旦将来 _empty_state()
                # 预填了 name/entity_id，扁平键写法会立刻污染 state.json。
                ps = state.get("protagonist_state", {})
                if ps.get("entity_id") == eid or ps.get("name") == ent.get("name"):
                    _set_dotted(state.setdefault("protagonist_state", {}), field, new_val)

        elif etype == "power_breakthrough":
            eid = payload.get("entity_id", subject)
            realm = payload.get("new_realm") or payload.get("realm") or payload.get("new")
            if eid and realm:
                ent = _put_entity(state, eid, {
                    "entity_type": "角色",
                    "name": payload.get("entity_name", eid),
                    "first_seen_chapter": evt["chapter"],
                })
                ent.setdefault("current_state", {})["realm"] = realm
                ps = state.get("protagonist_state", {})
                if ps.get("entity_id") == eid or ps.get("name") == ent.get("name"):
                    state.setdefault("protagonist_state", {})["realm"] = realm

        elif etype == "relationship_changed":
            from_e = payload.get("from_entity", "")
            to_e = payload.get("to_entity", "")
            rel_type = payload.get("relationship_type") or payload.get("type", "")
            if from_e and to_e and rel_type:
                existing = [r for r in state.get("relationships", [])
                            if r.get("from") == from_e and r.get("to") == to_e and r.get("type") == rel_type]
                if existing:
                    existing[0]["last_seen_chapter"] = evt["chapter"]
                else:
                    state.setdefault("relationships", []).append({
                        "from": from_e,
                        "to": to_e,
                        "type": rel_type,
                        "description": payload.get("description", ""),
                        "first_seen_chapter": evt["chapter"],
                        "last_seen_chapter": evt["chapter"],
                    })

        elif etype == "artifact_obtained":
            eid = payload.get("artifact_id") or payload.get("entity_id", subject)
            owner = payload.get("owner") or payload.get("holder", "")
            if eid:
                artifacts = state.setdefault("artifacts", [])
                if not any(a.get("artifact_id") == eid for a in artifacts):
                    artifacts.append({
                        "artifact_id": eid,
                        "name": payload.get("name", eid),
                        "owner": owner,
                        "obtained_chapter": evt["chapter"],
                    })

        elif etype == "world_rule_revealed":
            rule_id = payload.get("rule_id", f"rule_ch{evt['chapter']}")
            rules = state.setdefault("world_rules", [])
            if not any(r.get("rule_id") == rule_id for r in rules):
                rules.append({
                    "rule_id": rule_id,
                    "description": payload.get("description", payload.get("rule", "")),
                    "revealed_chapter": evt["chapter"],
                    "status": "active",
                })

        elif etype == "world_rule_broken":
            rule_id = payload.get("rule_id", "")
            desc = payload.get("description", payload.get("rule", ""))
            for rule in state.get("world_rules", []):
                matched = (rule_id and rule.get("rule_id") == rule_id) or (desc and rule.get("description") == desc)
                if matched:
                    rule["status"] = "broken"
                    rule["broken_chapter"] = evt["chapter"]
                    rule["broken_reason"] = payload.get("reason", "")
                    break

        elif etype == "promise_created":
            pid = payload.get("promise_id", f"promise_ch{evt['chapter']}")
            promises = state.setdefault("reader_promises", [])
            if not any(p.get("promise_id") == pid for p in promises):
                promises.append({
                    "promise_id": pid,
                    "description": payload.get("description", ""),
                    "created_chapter": evt["chapter"],
                    "status": "active",
                })

        elif etype == "promise_paid_off":
            pid = payload.get("promise_id", "")
            desc = payload.get("description", "")
            for p in state.get("reader_promises", []):
                matched = False
                if pid and p.get("promise_id") == pid:
                    matched = True
                elif desc and not pid and p.get("description") == desc:
                    matched = True
                if matched:
                    p["status"] = "paid_off"
                    p["paid_chapter"] = evt["chapter"]
                    break

        elif etype == "override_rule_added":
            state.setdefault("override_rules", []).append({
                "constraint_id": payload.get("constraint_id", ""),
                "old_rule": payload.get("old_rule", ""),
                "new_rule": payload.get("new_rule", ""),
                "rationale": payload.get("rationale", ""),
                "chapter": evt["chapter"],
                "status": "active",
            })

        elif etype == "override_rule_superseded":
            cid = payload.get("constraint_id", "")
            for rule in state.get("override_rules", []):
                if rule.get("constraint_id") == cid and rule.get("status") == "active":
                    rule["status"] = "superseded"

        elif etype == "open_loop_created":
            content = _loop_content(payload)
            loop = {
                "content": content,
                "urgency": payload.get("urgency", 50),
                "planted_chapter": evt["chapter"],
                "status": "active",
            }
            state.setdefault("foreshadowing", []).append(loop)
            # 与 StateProjectionWriter._apply_foreshadowing 同构的 plot_threads
            # 聚合路径（dashboard 消费）：created 按 content 去重，幂等。
            _apply_foreshadowing_event(
                state, evt["chapter"], "open_loop_created", payload,
            )

        elif etype == "open_loop_closed":
            for loop in state.get("foreshadowing", []):
                if loop.get("content") == payload.get("content"):
                    loop["status"] = "closed"
                    loop["closed_chapter"] = evt["chapter"]
            _apply_foreshadowing_event(
                state, evt["chapter"], "open_loop_closed", payload,
            )

    if unknown_events:
        # 只在真有未知事件时写这个键，避免给所有项目加噪声字段。
        state["_unknown_events"] = unknown_events
        logger.warning(
            "rebuild: %d 个未知事件类型未能重放（%s）——这些事件的效果缺失，"
            "检查是否需要升级或手工补投影",
            len(unknown_events),
            ", ".join(sorted({str(e["event_type"]) for e in unknown_events})),
        )

    return state


def _loop_content(payload: dict, event: Optional[dict] = None) -> str:
    """从 open_loop 事件 payload 多候选字段提取 content（统一委托
    foreshadowing_utils.coerce_loop_content，与 state/memory 投影两侧
    同一字符串；rebuild 回放时 event 为 None，subject 兜底走
    payload["_subject"] 扁平化字段）。"""
    from .foreshadowing_utils import coerce_loop_content
    return coerce_loop_content(payload, event)


def _apply_foreshadowing_event(state: dict, chapter: int, event_type: str,
                               payload: dict) -> None:
    """把单个 open_loop 事件聚合进 plot_threads.foreshadowing（与
    StateProjectionWriter._apply_foreshadowing 的幂等规则一致）。

    用于 rebuild_state_json 的独立 replay 路径，确保重建结果与增量
    投影路径写入的字段保持一致，避免 ssot rebuild 冲掉 plot_threads。
    """
    content = _loop_content(payload)
    if not content:
        return
    plot_threads = state.get("plot_threads")
    if not isinstance(plot_threads, dict):
        plot_threads = {}
        state["plot_threads"] = plot_threads
    rows = plot_threads.get("foreshadowing")
    if not isinstance(rows, list):
        rows = []
        plot_threads["foreshadowing"] = rows

    row = next(
        (r for r in rows
         if isinstance(r, dict) and str(r.get("content") or "").strip() == content),
        None,
    )
    if event_type == "open_loop_created":
        if row is not None:
            row.setdefault("planted_chapter", chapter)
            return
        new_row: dict = {"content": content, "status": "active",
                         "planted_chapter": chapter}
        target = _to_int(payload.get("target_chapter") or payload.get("due_chapter"))
        if target > 0:
            new_row["target_chapter"] = target
        tier = str(payload.get("tier") or "").strip()
        if tier:
            new_row["tier"] = tier
        rows.append(new_row)
    else:
        if row is None:
            rows.append({"content": content, "status": "resolved",
                         "resolved_chapter": chapter})
        elif str(row.get("status") or "") != "resolved":
            row["status"] = "resolved"
            row["resolved_chapter"] = chapter


def _to_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _set_dotted(target: dict, path: str, value) -> None:
    """按点号路径写入嵌套字典：'power.realm' -> target['power']['realm']。

    必须与 ``StateProjectionWriter._set_path`` 保持同一形状：写路径吃的是点号
    字段名，而读取方（context_manager / renderer / structural_checker）一律按
    嵌套字典取。若回放写成扁平键 ``{"power.realm": x}``，嵌套读取方全部落空。
    """
    if not isinstance(target, dict) or not path:
        return
    if "." not in path:
        target[path] = value
        return
    parts = path.split(".")
    cursor = target
    for part in parts[:-1]:
        nxt = cursor.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cursor[part] = nxt
        cursor = nxt
    cursor[parts[-1]] = value


def _count_entities(state: dict) -> int:
    """实体数（跨形状）：嵌套与扁平都按实体个数算，而不是顶层键数。"""
    from .entity_index_utils import flatten_entities
    return len(flatten_entities(state.get("entities_v3")))


def _entity_tools():
    """延迟导入实体形状工具（避免模块顶层引入 data_modules 相对导入问题）。"""
    from .entity_index_utils import coerce_entity_type, normalize_entities
    return coerce_entity_type, normalize_entities


def _get_entity(state: dict, entity_id: str) -> Optional[dict]:
    """按 id 取实体记录（兼容嵌套/扁平两种 entities_v3 形状）。"""
    _, _ = _entity_tools()
    from .entity_index_utils import flatten_entities
    return flatten_entities(state.get("entities_v3")).get(entity_id)


def _put_entity(state: dict, entity_id: str, defaults: dict) -> dict:
    """把实体写入 `entities_v3[entity_type][entity_id]`（权威嵌套形状）。

    回放可能先读到**扁平**旧形状（历史 rebuild 产物），此时整体归一成嵌套
    再继续写，保证一次 rebuild 之后 state.json 里不留混合形状。

    `defaults` 只在实体不存在时使用；返回可继续写入的记录对象。
    """
    coerce_type, normalize = _entity_tools()
    type_name = coerce_type(defaults.get("entity_type"))
    nested, _ = normalize(state.get("entities_v3"))
    state["entities_v3"] = nested
    bucket = nested.setdefault(type_name, {})
    if entity_id not in bucket:
        bucket[entity_id] = dict(defaults)
    return bucket[entity_id]


def _empty_state() -> dict:
    return {
        "schema_version": "5.1",
        "progress": {"current_chapter": 0, "chapter_status": {}, "last_updated": ""},
        "entities_v3": {t: {} for t in ENTITY_TYPES},
        "relationships": [],
        "foreshadowing": [],
        "protagonist_state": {},
        "world_rules": [],
        "reader_promises": [],
        "artifacts": [],
        "override_rules": [],
    }


_NON_EVENT_FIELDS = (
    "project_info", "chapter_meta", "review_checkpoints", "world_settings",
    "strand_tracker", "entities", "entity_state", "schema_version",
    "disambiguation_warnings", "disambiguation_pending",
)
# protagonist_state 是 dict 但会被 _empty_state 初始化为 {}，
# 事件日志可能向其中追加 character_state_changed 子字段；
# 需做子字段级补全（k not in new_dict）而非整字段跳过。
_DICT_MERGE_FIELDS = ("protagonist_state",)
# progress / plot_threads 被 _empty_state 或回放创建，因此「key 缺失才回填」
# 的条件恒为假，非事件子字段会被整体覆盖。二者改走专用合并（见下）。
_SPECIAL_MERGE_FIELDS = ("progress", "plot_threads", "relationships")
# progress 里由事件日志权威决定、不接受旧值回填的子字段。
_PROGRESS_EVENT_FIELDS = ("current_chapter", "last_updated")


def _merge_progress(old_v: object, new_v: object) -> dict:
    """progress 逐子字段合并。

    ``current_chapter`` / ``last_updated`` 以事件日志为准（既有 65 章的旧值不得
    覆盖事件日志推进的结果）；``chapter_status`` 逐章合并——事件推进过的章以事件
    为准，仅有增量写手记过、事件尚未涉及的章保留；其余子字段（total_words /
    current_volume / volumes_*）没有任何事件类型承载，必须整体回填，否则一次
    ``ssot rebuild`` 即把累计字数与卷进度清零。
    """
    merged = dict(old_v) if isinstance(old_v, dict) else {}
    if not isinstance(new_v, dict):
        return merged
    for k, v in new_v.items():
        if k in _PROGRESS_EVENT_FIELDS:
            merged[k] = v
        elif k == "chapter_status":
            status = dict(merged.get(k) or {}) if isinstance(merged.get(k), dict) else {}
            status.update(v if isinstance(v, dict) else {})
            merged[k] = status
        else:
            merged[k] = v
    return merged


def _merge_plot_threads(old_v: object, new_v: object) -> dict:
    """plot_threads 子字段级合并。

    ``foreshadowing`` 完全由 open_loop_* 事件驱动，以回放结果为准；
    ``active_threads`` 没有事件类型承载，须从既有 state.json 回填——这正是
    「白名单不可扩展」的反例：只要该键在回放中被创建过，整字段回填就永不触发。
    """
    merged = dict(new_v) if isinstance(new_v, dict) else {}
    if not isinstance(old_v, dict):
        return merged
    for k, v in old_v.items():
        if k not in merged:
            merged[k] = v
    return merged


def _merge_relationships(old_v: object, new_v: object) -> object:
    """把回放产出的边并入既有 relationships，**不改变其形状**。

    真实项目的 relationships 是按角色名分组的 dict（allies/enemies/neutral，
    由 update_state.py 写入），而回放按事件产出边列表。让列表直接覆盖 dict 会
    造成三连损坏：角色关系图整体丢失、status_reporter 的 relationships.get()
    抛 AttributeError、且下一次 save_state 会把该列表挪进 structured_relationships
    再 pop 掉（重建的边也一并消失）。

    事件里的 relationship_type 是自由文本，无法可靠归类进 allies/enemies/neutral，
    因此这里保留既有 dict 形状，把回放出的边挂到涉及的两个角色下的 relations
    列表（按 from/to/type 去重，rebuild 可重复执行）。既有形状为 list 时保持 list。
    """
    if not (isinstance(old_v, dict) and isinstance(new_v, list)):
        return new_v
    merged = copy.deepcopy(old_v)
    for edge in new_v:
        if not isinstance(edge, dict):
            continue
        key = (edge.get("from"), edge.get("to"), edge.get("type"))
        for side in (edge.get("from"), edge.get("to")):
            if not side:
                continue
            bucket = merged.get(side)
            if not isinstance(bucket, dict):
                bucket = {}
                merged[side] = bucket
            rows = bucket.get("relations")
            if not isinstance(rows, list):
                rows = []
                bucket["relations"] = rows
            if not any(isinstance(r, dict)
                       and (r.get("from"), r.get("to"), r.get("type")) == key
                       for r in rows):
                rows.append(copy.deepcopy(edge))
    return merged


def _merge_non_event_fields(old_state: dict, new_state: dict) -> dict:
    """把旧 state.json 中非事件日志产生的顶层字段合并进重建结果。

    仅回填 key 缺失（``k not in new_state``）的字段；事件日志能推进的
    字段（``k in new_state``）一律以重建结果为准，避免旧值覆盖新值
    （如既有 65 章的 progress.current_chapter 不应覆盖事件日志推进的 1）。

    ``_DICT_MERGE_FIELDS`` 中的字段（如 protagonist_state）：dict 时做
    子字段级补全——事件日志推进的子字段保留重建值，缺失子字段回填
    既有值；非 dict 类型仅整字段补缺。

    ``_SPECIAL_MERGE_FIELDS``（progress / plot_threads / relationships）走各自的
    合并策略：这些字段会被 _empty_state 或回放创建，"key 缺失才回填" 恒为假，
    若不显式处理，其非事件子字段会在每次 rebuild 时被静默擦除。
    """
    if not isinstance(old_state, dict) or not isinstance(new_state, dict):
        return new_state
    merged = new_state
    for k in _NON_EVENT_FIELDS:
        if k not in merged and k in old_state:
            merged[k] = old_state[k]
    for k in _DICT_MERGE_FIELDS:
        old_v = old_state.get(k)
        new_v = merged.get(k)
        if not isinstance(new_v, dict):
            if k not in merged and old_v is not None:
                merged[k] = old_v
        elif isinstance(old_v, dict):
            for sub_k, sub_v in old_v.items():
                if sub_k not in new_v:
                    new_v[sub_k] = sub_v
    special = {
        "progress": _merge_progress,
        "plot_threads": _merge_plot_threads,
        "relationships": _merge_relationships,
    }
    for k, merger in special.items():
        if k in old_state and k in merged:
            merged[k] = merger(old_state.get(k), merged.get(k))
        elif k not in merged and k in old_state:
            merged[k] = old_state[k]
    return merged


def rebuild_projections(project_root: Path) -> dict:
    """Rebuild all projections from event log. Returns summary.

    P0 fix: 重建时保留非事件字段（project_info/chapter_meta/review_checkpoints/
    world_settings/strand_tracker 等 init 初始化与审查流水线写入的顶层键），
    避免用户跑 ssot rebuild 擦掉项目元数据。事件日志可推进的字段以重建
    结果为准，二者互补。
    """
    state = rebuild_state_json(project_root)
    state_path = project_root / ".webnovel" / "state.json"

    from security_utils import atomic_write_json
    state_path.parent.mkdir(parents=True, exist_ok=True)

    # P0：保留既有 state.json 的非事件顶层字段（仅补缺，事件字段以重建为准）
    #
    # 读不出来时必须中止，不能降级成 warning 后照常覆盖：
    # ① 非事件字段会全部丢失；② 备份步骤会把这份损坏文件写成 .bak，
    # 回滚通道同时失效。要重建请先修复/移走 state.json。
    if state_path.is_file():
        try:
            # utf-8-sig：BOM 会让 json.loads 失败，从而跳过「保留非事件字段」
            # 的合并——用户手工编辑过的 project_info 等会被 rebuild 擦掉。
            existing = json.loads(state_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise StateCorruptionError(
                f"无法读取既有 state.json（{exc}），rebuild 已中止：{state_path}\n"
                "继续执行会用事件重放结果覆盖它，并把这份损坏文件写成 .bak。\n"
                "修复方式：① 从 .bak / 版本库恢复 state.json 后重试；"
                "② 确认要从事件重建时，先手工备份再删除 state.json。"
            ) from exc
        state = _merge_non_event_fields(existing, state)

    atomic_write_json(state_path, state, use_lock=True, backup=True)

    # 先发布 projection_rebuilt 事件，再统计（避免 event_count 恒少 1）
    publish_event(project_root, "projection_rebuilt", {"target": "state.json"})
    event_count = sum(1 for _ in _event_log_dir(project_root).glob("*.event.json"))

    # Render markdown projections after rebuild
    try:
        from .state_projection_renderer import render_all_projections
        render_all_projections(project_root)
    except Exception as exc:
        logger.warning("Markdown projection render failed during rebuild: %s", exc)

    summary = {
        "projection": "state.json",
        "event_count": event_count,
        "chapters_in_state": len(state.get("progress", {}).get("chapter_status", {})),
        "entities_in_state": _count_entities(state),
    }
    # 未知事件必须出现在 CLI 输出里，而不是只写进日志——用 rebuild 做
    # 灾难恢复的人要看得到「有些事件没被重放」。
    unknown = state.get("_unknown_events") or []
    if unknown:
        summary["unknown_event_count"] = len(unknown)
        summary["unknown_event_types"] = sorted({
            str(e.get("event_type")) for e in unknown if e.get("event_type")
        })
    return summary


# ── Consistency verification ─────────────────────────────────────────


#: `state.json` 里表示「这章已入库」的状态值。`chapter_committed` 是本项目
#: 的实际取值（真书 31 章全是它），`accepted*` 为兼容旧数据。
COMMITTED_STATUSES = frozenset({
    "accepted", "chapter_accepted", "committed", "chapter_committed",
})

# ── 漂移方向与处置建议 ────────────────────────────────────────────────
#
# 为什么需要方向：`ssot verify` 报「漂移」时，两种原因的处置**完全相反**。
# 行业结论是「不要用 rebuild 修写侧 bug」——rebuild 只重建读模型，写侧写坏的
# 事件会被忠实重现。更糟的一种：`state` 里有投影、事件日志却没有对应事件时，
# rebuild 会把这些投影**删掉**（它只按事件重建）。把这条约束只写在文档里，
# 模型/人看到漂移最自然的动作仍然是 rebuild，所以方向必须进结构化输出。

DIRECTION_READ_MODEL_LAGGING = "read_model_lagging"   # 事件有、投影缺 → 重跑投影
DIRECTION_EVENT_MISSING = "event_missing"             # 投影有、事件缺 → 补事件（rebuild 会删数据）
DIRECTION_UNKNOWN_EVENT = "unknown_event"             # 事件无法重放 → 升级/补投影

ACTION_RETRY = "retry"
ACTION_REBUILD = "rebuild"
ACTION_BACKFILL = "backfill"
ACTION_UPGRADE = "upgrade"

ACTION_HINTS = {
    ACTION_RETRY: "projections retry --chapter N（只重跑该章投影，幂等）",
    ACTION_REBUILD: "ssot rebuild（重放全部事件；仅适用于「投影落后」）",
    ACTION_BACKFILL: "补事件（backfill）——**rebuild 无法修复，它会删掉这些投影**",
    ACTION_UPGRADE: "升级事件版本或补 upcaster，再重跑投影",
}

#: 字段 → (direction, action)。未列出的字段按 read_model_lagging/retry 处理。
_DRIFT_ROUTING = {
    "_unknown_events": (DIRECTION_UNKNOWN_EVENT, ACTION_UPGRADE),
    "progress.chapter_status": (DIRECTION_READ_MODEL_LAGGING, ACTION_RETRY),
    # foreshadowing 是**跨章累积**字段：`_apply_foreshadowing` 只应用当前章的
    # open_loop 事件，单章 `retry` 补不齐历史差额。所以建议直接 rebuild
    # （它重放全部事件重建 plot_threads，且 `_SPECIAL_MERGE_FIELDS` 会保留
    # 该字段的其它子键）。issue #30 的抱怨正是「retry 了但警告依旧」。
    "foreshadowing": (DIRECTION_READ_MODEL_LAGGING, ACTION_REBUILD),
    "entities_v3": (DIRECTION_READ_MODEL_LAGGING, ACTION_RETRY),
    "world_rules": (DIRECTION_READ_MODEL_LAGGING, ACTION_RETRY),
    "reader_promises": (DIRECTION_READ_MODEL_LAGGING, ACTION_RETRY),
    "artifacts": (DIRECTION_READ_MODEL_LAGGING, ACTION_RETRY),
    "override_rules": (DIRECTION_READ_MODEL_LAGGING, ACTION_RETRY),
    "relationships": (DIRECTION_READ_MODEL_LAGGING, ACTION_RETRY),
}


def annotate_direction(drifts: list[dict]) -> list[dict]:
    """给每条漂移补 `direction` / `action` / `action_hint`。

    显式带了 `direction` 的条目（例如「已提交但无事件」）原样保留——
    那类检测的判据比字段名更细，不该被字段路由覆盖。
    """
    for drift in drifts:
        if drift.get("direction"):
            drift.setdefault("action_hint", ACTION_HINTS.get(drift.get("action", ""), ""))
            continue
        field = str(drift.get("field") or "")
        detail = str(drift.get("detail") or "")
        direction, action = _DRIFT_ROUTING.get(
            field, (DIRECTION_READ_MODEL_LAGGING, ACTION_RETRY),
        )
        # legacy dict 形状是旧版 rebuild 的产物，只有再 rebuild 一次才能变回字符串
        if "legacy dict" in detail:
            action = ACTION_REBUILD
        if drift.get("severity") == "info":
            # info 不是漂移（例如 entities_v3 已迁到 index.db），不附带行动建议
            drift.setdefault("direction", "none")
            drift.setdefault("action", "none")
            drift.setdefault("action_hint", "")
            continue
        drift.setdefault("direction", direction)
        drift.setdefault("action", action)
        drift.setdefault("action_hint", ACTION_HINTS.get(action, ""))
    return drifts


def format_verify_report(drifts: list[dict]) -> str:
    """按方向分组的可读报告。`verify` 的 CLI 与 `--json` 共用同一份数据。"""
    if not drifts:
        return "State is consistent with event log."

    lines: list[str] = []
    real = [d for d in drifts if d.get("severity") != "info"]
    infos = [d for d in drifts if d.get("severity") == "info"]

    for drift in real:
        lines.append(
            f"{str(drift.get('severity', 'warning')).upper()} "
            f"{drift.get('field', '')}: {drift.get('detail', '')}"
        )
        action = drift.get("action") or ""
        hint = drift.get("action_hint") or ACTION_HINTS.get(action, "")
        if hint:
            lines.append(f"    -> 方向 {drift.get('direction')} · 建议 {action}：{hint}")

    for drift in infos:
        lines.append(f"INFO {drift.get('field', '')}: {drift.get('detail', '')}")

    # 只要出现 event_missing，就把「rebuild 会删数据」这句话放到报告末尾——
    # 它是这类漂移最容易被忽略的后果，也是 verify 存在的意义。
    if any(d.get("direction") == DIRECTION_EVENT_MISSING for d in real):
        lines.append("")
        lines.append(
            "[!] 存在 event_missing：这些章在 state.json 里有投影，事件日志里却没有"
            "对应事件。`ssot rebuild` 会按事件重建，从而**删掉**这些投影——"
            "请先补事件，不要 rebuild。"
        )
    return "\n".join(lines)


def _count_foreshadowing(state: dict) -> int:
    """伏笔条数：`plot_threads.foreshadowing` 优先，兼容顶层 legacy 字段。"""
    if not isinstance(state, dict):
        return 0
    threads = state.get("plot_threads")
    if isinstance(threads, dict):
        nested = threads.get("foreshadowing")
        if isinstance(nested, list) and nested:
            return len(nested)
    top = state.get("foreshadowing")
    return len(top) if isinstance(top, list) else 0


def verify_consistency(project_root: Path) -> list[dict]:
    """Compare state.json projection against event log. Returns list of drifts."""
    drifts = []

    state_path = project_root / ".webnovel" / "state.json"
    try:
        # utf-8-sig：BOM 不该被当成「state.json unreadable」
        actual_state = json.loads(state_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return [{"severity": "error", "detail": "state.json missing or unreadable"}]

    events = read_events(project_root)
    expected = rebuild_state_json(project_root, events=events)

    # 未知事件：重放器不认识的内容不会体现在 expected 里，因此下面的逐字段
    # 比对**必然**判为一致——但"没重放"本身就是一种漂移（投影不完整）。
    # 单独报一条，否则 `ssot verify` 会对一个缺数据的项目说"一致"。
    unknown = expected.get("_unknown_events") or []
    if unknown:
        types = sorted({str(e.get("event_type")) for e in unknown if e.get("event_type")})
        drifts.append({
            "severity": "warning",
            "field": "_unknown_events",
            "detail": (
                f"{len(unknown)} 个事件无法重放（类型: {', '.join(types)}）——"
                f"这些事件的效果不在投影里，项目状态可能不完整。"
                f"检查是否需要升级，或手工补投影。"
            ),
            "unknown_event_types": types,
            "unknown_event_count": len(unknown),
        })

    # Compare chapter_status
    # progress.chapter_status 只报事件日志有而 state 缺的（缺口是真漂移；
    # state 超集——增量 chapter-commit 累积 + P0 合并保留 chapter_meta——合法）
    actual_chs = set((actual_state.get("progress") or {}).get("chapter_status") or {})
    expected_chs = set((expected.get("progress") or {}).get("chapter_status") or {})
    missing_chs = expected_chs - actual_chs
    if missing_chs:
        drifts.append({
            "severity": "warning",
            "field": "progress.chapter_status",
            "actual": sorted(actual_chs),
            "expected": sorted(expected_chs),
            "detail": f"Event log projects chapters {sorted(missing_chs)} not in state.json",
        })

    # 值形状一致性：事件日志推进过的章节，state 中值必须与事件 status 归一
    # 一致。legacy dict 形状 {"status":...} 视为值漂移（旧版 rebuild 产物——
    # 会让 doctor/_project_total_words 的 str 比较全部失效），单独报 dict 漂移。
    actual_cs = (actual_state.get("progress") or {}).get("chapter_status") or {}
    expected_cs = (expected.get("progress") or {}).get("chapter_status") or {}

    def _norm_status(v):
        s = str(v or "").strip()
        if s.startswith("chapter_"):
            return s[len("chapter_"):]
        return s

    shape_mismatch = []
    legacy_dict_chs = []
    for ch in expected_chs & set(actual_cs):
        exp_v = expected_cs.get(ch)
        act_v = actual_cs.get(ch)
        if isinstance(act_v, dict):
            legacy_dict_chs.append(ch)
        elif _norm_status(act_v) != _norm_status(exp_v):
            shape_mismatch.append(ch)
    if shape_mismatch:
        drifts.append({
            "severity": "warning",
            "field": "progress.chapter_status",
            "actual": {ch: actual_cs.get(ch) for ch in sorted(shape_mismatch)},
            "expected": {ch: expected_cs.get(ch) for ch in sorted(shape_mismatch)},
            "detail": f"chapter_status 值与事件日志不一致: {sorted(shape_mismatch)}",
        })
    if legacy_dict_chs:
        drifts.append({
            "severity": "warning",
            "field": "progress.chapter_status",
            "actual": {ch: actual_cs.get(ch) for ch in sorted(legacy_dict_chs)},
            "detail": ("chapter_status 含 legacy dict 形状 {"
                       "'status','last_event_seq'}: "
                       f"{sorted(legacy_dict_chs)}（旧版 rebuild 产物，"
                       "运行 ssot rebuild 可修复为字符串形状）"),
        })

    # Compare foreshadowing count（多报少不报：顶层孤儿闭合合法——
    # created 无顶层条目而 closed 补了，如 凡尘之舞 顶层 26 vs 27）
    # foreshadowing 的**权威位置是 `plot_threads.foreshadowing`**：
    # `state_projection_writer._apply_foreshadowing()` 只写嵌套那份，顶层
    # `foreshadowing` 是 legacy 形状。此前只读顶层 → 真书恒报
    # 「State has 0 loops, event log projects 12」，而 retry 修不了它
    # （因为字段根本不在那个位置，issue #30）。
    actual_fs = _count_foreshadowing(actual_state)
    expected_fs = _count_foreshadowing(expected)
    if expected_fs > actual_fs:
        drifts.append({
            "severity": "warning",
            "field": "foreshadowing",
            "actual": actual_fs,
            "expected": expected_fs,
            "detail": f"State has {actual_fs} loops, event log projects {expected_fs}",
        })

    # Compare entities_v3 —— 必须跨形状比较**实体 id 集合**。
    #
    # 两道坑，都会让健康项目恒定误报 drift，而文档给的补救正是 ssot rebuild：
    #   ① 形状不同：state 侧是权威嵌套 {"角色": {id: {...}}}，旧 rebuild 产物
    #      是扁平 {id: {...}}。直接比顶层 keys 等于拿「类型名」比「实体 id」，
    #      恒不相等。
    #   ② 字段可能被合法移除：StateManager.save_state() 会把 entities_v3 整
    #      字段 pop 掉（v5.1 起实体存 index.db），所以正常写作流程下 state.json
    #      里根本没有该键。此时「事件日志有 4 个实体、state 里 0 个」不是漂移，
    #      而是设计如此——实体真值在 index.db。
    from .entity_index_utils import flatten_entities

    actual_has_entity_field = "entities_v3" in actual_state
    actual_ent = set(flatten_entities(actual_state.get("entities_v3")))
    expected_ent = set(flatten_entities(expected.get("entities_v3")))
    if not actual_has_entity_field:
        if expected_ent:
            drifts.append({
                "severity": "info",
                "field": "entities_v3",
                "expected_count": len(expected_ent),
                "detail": ("state.json 无 entities_v3（v5.1 起实体存 index.db，"
                           f"save_state 会移除该字段）；事件日志可回放出 {len(expected_ent)} 个，"
                           "不视为漂移"),
            })
    elif not expected_ent <= actual_ent:
        # 方向很重要：state 是**超集**是合法的（增量写入的实体可能还没发事件），
        # 只有「事件日志有、state 缺」才是真漂移——这是 rebuild 要修的那种。
        missing_ent = expected_ent - actual_ent
        extra_ent = actual_ent - expected_ent
        drifts.append({
            "severity": "warning",
            "field": "entities_v3",
            "actual_count": len(actual_ent),
            "expected_count": len(expected_ent),
            "detail": (f"事件日志有 {len(missing_ent)} 个实体未出现在 state.json"
                       f"（缺失: {', '.join(sorted(missing_ent)[:5])}"
                       f"{' …' if len(missing_ent) > 5 else ''}；"
                       f"state={len(actual_ent)}, log={len(expected_ent)}）"),
            "missing_entities": sorted(missing_ent),
            "extra_entities": sorted(extra_ent),
        })

    # Compare collection counts for fields rebuild_state_json now produces
    # 这些字段**不由 state 投影持久化**：`state_projection_writer` 只写
    # `plot_threads.foreshadowing`，而 `world_rules` / `reader_promises` 是
    # `rebuild_state_json` 回放时临时产出的视图。state.json 里没有它们不是
    # 漂移——此前按 warning 报，`projections retry` 永远修不掉（issue #30）。
    # 这些字段**不由 state 投影持久化**：`state_projection_writer` 只增量维护
    # state_deltas / foreshadowing / strand_tracker，而 world_rules /
    # reader_promises / artifacts / override_rules 只是 `rebuild_state_json`
    # 回放时产出的视图（权威数据在 memory / index.db / override_contracts.json）。
    #
    # issue #30 追加报告：artifacts 也在此列——旧逻辑把它当 state 持久化字段，
    # 报 `State has 0 artifacts, event log projects 229` 并建议 retry，而
    # 单章 `projections retry` 永远不会往 state.json 写 artifacts，警告恒不消失。
    # 对这类字段：state 里缺失或只是历史快照都不算漂移，只报 INFO 并写明权威位置。
    _EVENT_ONLY_FIELDS = frozenset({
        "world_rules", "reader_promises", "artifacts", "override_rules",
    })
    _EVENT_ONLY_AUTHORITY = {
        "world_rules": "memory 投影 / 事件回放",
        "reader_promises": "memory 投影 / 事件回放",
        "artifacts": "index.db（artifact_obtained → index/vector 投影）",
        "override_rules": "override_contracts.json 与事件日志",
    }

    for field in ("relationships", "world_rules", "reader_promises", "artifacts", "override_rules"):
        actual_val = actual_state.get(field)
        expected_val = expected.get(field)
        if field in _EVENT_ONLY_FIELDS:
            expected_count = len(expected_val or [])
            if actual_val is None and not expected_count:
                continue
            actual_count = len(actual_val) if isinstance(actual_val, (list, dict)) else 0
            if actual_val is None:
                state_desc = "不持久化该字段"
            elif isinstance(actual_val, list) and actual_count != expected_count:
                state_desc = f"含 {actual_count} 条历史快照（不由增量投影维护，已过期）"
            else:
                state_desc = f"含 {actual_count} 条"
            drifts.append({
                "severity": "info",
                "field": field,
                "actual_count": actual_count if actual_val is not None else None,
                "expected_count": expected_count,
                "detail": (
                    f"{state_desc}；权威位置：{_EVENT_ONLY_AUTHORITY.get(field, '事件回放')}；"
                    f"事件可回放 {expected_count} 条，state.json 不是该字段的读模型，不视为漂移"
                ),
            })
            continue
        # 形状不同则计数不可比：真实项目的 relationships 是按角色/关系名分组的
        # dict（update_state.py 写入），而回放按事件产出边 list。拿 dict 的键数
        # 去比 list 的行数是在比「角色数」和「边数」两个不同的量，会让健康项目
        # 恒定误报 drift 并把操作者引向 ssot rebuild——而那正是破坏数据的那一步。
        if isinstance(actual_val, dict) != isinstance(expected_val, dict):
            continue
        actual_count = len(actual_val or [])
        expected_count = len(expected_val or [])
        if actual_count != expected_count:
            drifts.append({
                "severity": "warning",
                "field": field,
                "actual": actual_count,
                "expected": expected_count,
                "detail": f"State has {actual_count} {field}, event log projects {expected_count}",
            })

    if not drifts:
        drifts.append({"severity": "info", "detail": "State is consistent with event log."})
    return annotate_direction(drifts)


# ── CLI ───────────────────────────────────────────────────────────────


def cmd_ssot(args) -> int:
    project_root = Path(args.project_root).expanduser().resolve()

    if args.action == "verify":
        drifts = verify_consistency(project_root)
        if getattr(args, "json", False):
            print(json.dumps(drifts, ensure_ascii=False, indent=2))
        else:
            print(format_verify_report(drifts))
        return 0 if all(d["severity"] == "info" for d in drifts) else 1

    if args.action == "rebuild":
        try:
            summary = rebuild_projections(project_root)
        except StateCorruptionError as exc:
            print(f"❌ {exc}", file=sys.stderr)
            return 1
        print(f"Rebuilt {summary['projection']}: "
              f"{summary['event_count']} events → "
              f"{summary['chapters_in_state']} chapters, "
              f"{summary['entities_in_state']} entities")
        # 未知事件是「重建结果不完整」的信号，不能只留在日志里——
        # 用 rebuild 做灾难恢复的人需要看到它。
        unknown_count = summary.get("unknown_event_count")
        if unknown_count:
            print(
                f"⚠️ {unknown_count} 个事件类型未被重放"
                f"（{', '.join(summary.get('unknown_event_types') or [])}）"
                f"——这些事件的效果不在重建结果里，"
                f"检查是否需要升级或手工补投影",
                file=sys.stderr,
            )
            return 1
        return 0

    if args.action == "events":
        events = read_events(project_root,
                             event_type=getattr(args, 'event_type', None),
                             chapter=getattr(args, 'chapter', None))
        print(json.dumps(events, ensure_ascii=False, indent=2))
        return 0

    return 1


def main():
    import argparse
    ap = argparse.ArgumentParser(description="SSOT enforcer — event log consistency")
    ap.add_argument("--project-root", required=True, help="Book project root")
    sub = ap.add_subparsers(dest="action", required=True)

    p_verify = sub.add_parser("verify", help="Check state.json consistency against event log")
    p_verify.add_argument("--json", action="store_true",
                          help="输出结构化漂移列表（含 direction/action）")
    sub.add_parser("rebuild", help="Rebuild state.json from event log")
    p_events = sub.add_parser("events", help="Read event log")
    p_events.add_argument("--event-type", help="Filter by event type")
    p_events.add_argument("--chapter", type=int, help="Filter by chapter")

    args = ap.parse_args()
    raise SystemExit(cmd_ssot(args))
