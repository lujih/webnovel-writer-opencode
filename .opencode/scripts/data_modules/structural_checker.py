#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

try:
    from .strand_utils import STRAND_ALIASES as _STRAND_ALIASES
    from .strand_utils import dominant_strand, parse_strands
except ImportError:  # 直接作为脚本运行
    from strand_utils import STRAND_ALIASES as _STRAND_ALIASES
    from strand_utils import dominant_strand, parse_strands


def _normalize_strand(value: Any) -> str:
    """规范化为 canonical label：单值 `quest`，组合 `quest+constellation`。

    无法解析时返回空串（调用方决定回退或阻断）。
    """
    return "+".join(parse_strands(value))


def _contract_file(project_root: Path, chapter: int) -> Path | None:
    for name in (f"chapter_{chapter:03d}.json", f"chapter_{chapter:04d}.json",
                 f"chapter_{chapter}.json"):
        candidate = project_root / ".story-system" / "chapters" / name
        if candidate.is_file():
            return candidate
    return None


def _contract_strand(project_root: Path, chapter: int) -> str:
    """从章级合同读取本章计划 strand（权威来源）。

    issue #38：`--intended-strand` 由调用方随意传入即可翻转 strand_balance
    的结论，绕过成本为零。合同里的 `chapter_directive.strand` 才是计划值。
    """
    path = _contract_file(project_root, chapter)
    if path is None:
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    containers = [data]
    for key in ("chapter_directive", "chapter_meta", "meta"):
        value = data.get(key)
        if isinstance(value, dict):
            containers.append(value)
    for container in containers:
        for key in ("strand", "dominant_strand", "intended_strand"):
            strand = _normalize_strand(container.get(key))
            if strand:
                return strand
    return ""


def run_checks(project_root: Path, chapter: int, intended_strand: str = "") -> dict[str, Any]:
    checks = []
    state, load_error = _load_state(project_root)

    # state.json 读不出来时，先报一条 blocking——「无法判断」不等于「通过」。
    # 这一步放在最前面，是为了让报告的第一条就说明原因，而不是让下面 6 条
    # 检查各自基于空 state 得出"看起来正常"的结论。
    if load_error is not None:
        checks.append({
            "name": "state_readable",
            "passed": False,
            "severity": "blocking",
            "detail": (
                f"state.json 无法读取（{load_error}）。"
                f"结构性检查无法进行——请先修复或从 .bak 恢复，"
                f"再运行 `ssot rebuild` 重建投影。"
            ),
        })

    checks.append(_check_strand_balance(
        state, chapter, intended_strand,
        contract_strand=_contract_strand(project_root, chapter),
        project_root=project_root,
    ))
    checks.append(_check_entity_freshness(state, chapter))
    checks.append(_check_memory_bloat(project_root))
    checks.append(_check_debt_burden(state, project_root, chapter))
    checks.append(_check_contract_coverage(project_root, chapter))
    checks.append(_check_entity_name_consistency(state))

    passed = not any(c["severity"] == "blocking" and not c["passed"] for c in checks)
    result: dict[str, Any] = {"chapter": chapter, "passed": passed, "checks": checks}
    if load_error is not None:
        result["state_error"] = str(load_error)
    return result


def _load_state(project_root: Path) -> tuple[dict, Exception | None]:
    """读取 state.json，返回 ``(state, error)``。

    为什么不再直接抛：本模块是 LLM 审查之前的确定性检查层，结论直接决定
    `blocking` 与 `passed`。自己崩掉会让整条审查链路以 traceback 中断，
    而正确语义是「报一条 blocking 检查未通过」。

    用 `utf-8-sig` 读取：Windows 记事本 / VS Code 的「UTF-8 with BOM」是
    中文作者的默认保存格式，BOM 会让 `json.loads` 报
    "Unexpected UTF-8 BOM"——合法文件被误判成损坏。仓库里 7 处已用
    `utf-8-sig`（chapter_commit / review_pipeline / skill_runner /
    story_system_engine …），此处同样对齐。
    """
    state_file = project_root / ".webnovel" / "state.json"
    if not state_file.is_file():
        return {}, None
    try:
        return json.loads(state_file.read_text(encoding="utf-8-sig")), None
    except (OSError, ValueError) as exc:
        return {}, exc


def _check_strand_balance(
    state: dict,
    chapter: int,
    intended_strand: str = "",
    contract_strand: str = "",
    project_root: Path | None = None,
) -> dict:
    tracker = state.get("strand_tracker") or {}
    history = tracker.get("history") or []
    result = {
        "name": "strand_balance",
        "passed": True,
        "severity": "blocking",
        "detail": "",
        "fix": "",
    }

    if not history:
        return result

    intended_strand = _normalize_strand(intended_strand) or str(intended_strand or "").strip().lower()
    contract_strand = _normalize_strand(contract_strand) or contract_strand
    # 传参与合同冲突时直接阻断：调用方不能用一个自选字符串改变判定。
    if intended_strand and contract_strand and intended_strand != contract_strand:
        result["passed"] = False
        result["detail"] = (
            f"--intended-strand={intended_strand} 与合同 chapter_directive.strand="
            f"{contract_strand} 不一致"
        )
        result["fix"] = (
            "不要手传 strand：从章级合同读取，或修正合同/调用方。"
            "用不同值翻转 strand_balance 结论等于绕过门禁。"
        )
        return result
    effective_strand = contract_strand or intended_strand
    effective_parts = parse_strands(effective_strand)

    # count consecutive same dominant
    last = _row_dominant(history[-1])
    streak_chapters = []
    consecutive = 0
    for entry in reversed(history):
        if _row_dominant(entry) == last:
            consecutive += 1
            streak_chapters.append(_safe_int(entry.get("chapter")))
        else:
            break
    if last == "quest" and consecutive > 5:
        planned = _quest_arc_is_planned(project_root, streak_chapters)
        if planned:
            # 卷纲本身排了连续 quest 弧：按计划判定，不按实际连续计数阻断。
            result["passed"] = True
            result["severity"] = "warning"
            result["detail"] = (
                f"quest 连续主导 {consecutive} 章（上限 5 章），但各章合同均计划为 "
                f"quest 弧，不按漂移阻断"
            )
            result["fix"] = "如非计划内，请调整卷纲/章纲的 strand 分配"
            return result
        if {"fire", "constellation"} & set(effective_parts):
            result["passed"] = True
            result["detail"] = (
                f"quest 连续主导 {consecutive} 章（上限 5 章），"
                f"但本章合同设定为 {effective_strand} 线，正在修复中"
            )
            result["fix"] = ""
            return result
        result["passed"] = False
        result["detail"] = f"quest 连续主导 {consecutive} 章（上限 5 章）"
        result["fix"] = "切换到 Fire（感情线）或 Constellation（世界观线）"
        return result

    # If intended_strand matches the missing strand, this chapter is actively fixing it
    if effective_parts:
        last_const = _last_seen_chapter(history, tracker, "constellation")
        if "constellation" in effective_parts and (last_const == 0 or chapter - last_const > 8):
            result["passed"] = True
            detail_msg = "本章已设定为 constellation 线，正在修复中"
            if last_const == 0:
                detail_msg += "（从未激活）"
            else:
                detail_msg += f"（上次: 第{last_const}章）"
            result["detail"] = detail_msg
            result["fix"] = ""
            return result
        # Similarly for fire strand intent
        last_fire = _last_seen_chapter(history, tracker, "fire")
        if "fire" in effective_parts and (last_fire == 0 or chapter - last_fire > 8):
            result["passed"] = True
            detail_msg = "本章已设定为 fire 线，正在修复中"
            if last_fire == 0:
                detail_msg += "（从未激活）"
            else:
                detail_msg += f"（上次: 第{last_fire}章）"
            result["detail"] = detail_msg
            result["fix"] = ""
            return result

    # constellation check
    # issue #39：以「最近一次实际包含该 strand 节拍的章节」为准——主 strand 或
    # 混合章（如 Quest + Constellation）的次要 strand 都算出现过。
    last_const = _last_seen_chapter(history, tracker, "constellation")
    if last_const == 0 and chapter > 8:
        result["passed"] = False
        result["detail"] = f"constellation 从未激活（当前第{chapter}章），最高容忍 8 章"
        result["fix"] = "本章或下一章必须安排世界观展开：新势力/新地点/设定揭示/身世线索"
    elif last_const > 0:
        gap = chapter - last_const
        if gap > 8:
            result["passed"] = False
            result["detail"] = f"constellation 已 {gap} 章未出现（上限 8 章）"
            result["fix"] = "安排世界观展示内容"

    return result


def _row_strands(row: Any) -> list[str]:
    """history 行包含的全部 strand：优先 `strands` 组合，回退旧的 `dominant`。"""
    if not isinstance(row, dict):
        return []
    return parse_strands(row.get("strands")) or parse_strands(row.get("dominant"))


def _row_dominant(row: Any) -> str:
    if not isinstance(row, dict):
        return ""
    return dominant_strand(row.get("dominant")) or (
        _row_strands(row)[0] if _row_strands(row) else ""
    )


def _last_seen_chapter(history: list, tracker: dict, name: str) -> int:
    """最近一次包含 ``name`` strand 的章节号（history 与 tracker 取较大者）。"""
    from_history = max(
        (
            _safe_int(row.get("chapter"))
            for row in history
            if isinstance(row, dict) and name in _row_strands(row)
        ),
        default=0,
    )
    return max(from_history, _safe_int(tracker.get(f"last_{name}_chapter")))


def _quest_arc_is_planned(project_root: Path | None, streak_chapters: list[int]) -> bool:
    """判断连续 quest 弧是否是卷纲计划内的。

    只看 state 里的实际 dominant 无法区分「写偏了」与「卷纲本来就这么排」。
    这里回查各章合同的计划 strand：全部为 quest 才算计划内（至少要有 2 份
    合同可读，否则证据不足，仍按漂移处理）。
    """
    if project_root is None:
        return False
    numbers = [n for n in streak_chapters if n > 0]
    planned = 0
    checked = 0
    for number in numbers:
        strand = _contract_strand(project_root, number)
        if not strand:
            continue
        checked += 1
        # 混合合同（`quest+constellation`）仍以 quest 为主，按计划内的 quest 弧算
        if dominant_strand(strand) == "quest":
            planned += 1
    return checked >= 2 and planned == checked


def _check_entity_freshness(state: dict, chapter: int) -> dict:
    result = {
        "name": "entity_freshness",
        "passed": True,
        "severity": "blocking",
        "detail": "",
        "fix": "",
    }
    protag = state.get("protagonist_state") or {}
    location = protag.get("location") or {}
    last_chapter = _safe_int(location.get("last_chapter"))
    if last_chapter <= 0:
        return result

    gap = chapter - last_chapter
    if gap >= 5:
        current_value = (location.get("current") or "").strip()
        if current_value:
            # Location value exists — data-agent IS writing location.
            # The last_chapter field is stale but the data is maintained.
            result["severity"] = "warning"
            result["passed"] = True
            result["detail"] = f"主角位置 last_chapter {gap} 章未更新（最后: 第{last_chapter}章），但 location.current 值存在"
            result["fix"] = "data-agent 需确保写入 location.current 时同步更新 last_chapter"
            return result
        result["passed"] = False
        result["detail"] = f"主角位置 {gap} 章未更新（最后: 第{last_chapter}章）"
        result["fix"] = "data-agent 需输出 location.current state_delta（即使位置未变）"
    return result


def _check_memory_bloat(project_root: Path) -> dict:
    result = {
        "name": "memory_bloat",
        "passed": True,
        "severity": "warning",
        "detail": "",
        "fix": "",
    }
    mem_file = project_root / ".webnovel" / "memory_scratchpad.json"
    if not mem_file.is_file():
        return result

    try:
        data = json.loads(mem_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return result

    # Support both flat list (legacy) and dict-of-buckets format
    if isinstance(data, dict):
        entries = []
        for v in data.values():
            if isinstance(v, list):
                entries.extend(v)
    elif isinstance(data, list):
        entries = data
    else:
        return result

    if not entries:
        return result

    outdated = sum(1 for e in entries if isinstance(e, dict) and e.get("status") == "outdated")
    ratio = outdated / len(entries)
    if ratio > 0.30:
        result["passed"] = False
        result["detail"] = f"记忆过期率 {ratio:.1%}（{outdated}/{len(entries)}），超过 30% 阈值"
        result["fix"] = "运行 memory-compact 清理过期条目"
    return result


def _check_debt_burden(state: dict, project_root=None, chapter=0):
    result = {
        "name": "debt_burden",
        "passed": True,
        "severity": "warning",
        "detail": "",
        "fix": "",
    }
    threshold = max(10, chapter // 2) if chapter > 0 else 10
    # Prefer index.db if available
    if project_root:
        db_path = Path(project_root) / ".webnovel" / "index.db"
        if db_path.is_file():
            import sqlite3
            conn = sqlite3.connect(str(db_path))
            try:
                total = conn.execute(
                    "SELECT COUNT(*) FROM chase_debt WHERE status='active'"
                ).fetchone()[0]
                overdue = conn.execute(
                    "SELECT COUNT(*) FROM chase_debt WHERE status='active' AND due_chapter < ?",
                    (chapter,)
                ).fetchone()[0]
                if total > threshold:
                    result["passed"] = False
                    result["detail"] = f"active debts {total} (threshold {threshold}), {overdue} overdue"
                    result["fix"] = "resolve overdue foreshadowing in upcoming chapters"
                elif overdue > 0:
                    result["passed"] = False
                    result["detail"] = f"{overdue} debts overdue"
                    result["fix"] = "check overdue foreshadowing, repay in upcoming chapters"
                return result
            finally:
                conn.close()
    # Fallback: read from state.json
    foreshadowing = (state.get("plot_threads") or {}).get("foreshadowing") or []
    unresolved = [f for f in foreshadowing if f.get("status") == "未回收"]
    if len(unresolved) > threshold:
        result["passed"] = False
        result["detail"] = f"unresolved foreshadowing {len(unresolved)} (threshold {threshold})"
        result["fix"] = "resolve or mark abandoned for overdue foreshadowing"
    return result


def _check_contract_coverage(project_root: Path, chapter: int) -> dict:
    result = {
        "name": "contract_coverage",
        "passed": True,
        "severity": "blocking",
        "detail": "",
        "fix": "",
    }
    # Try :03d first, then :04d, then unpadded (legacy formats)
    candidates = [
        project_root / ".story-system" / "chapters" / f"chapter_{chapter:03d}.json",
        project_root / ".story-system" / "chapters" / f"chapter_{chapter:04d}.json",
        project_root / ".story-system" / "chapters" / f"chapter_{chapter}.json",
    ]
    contract = None
    for c in candidates:
        if c.is_file():
            contract = c
            break
    if contract is None:
        result["passed"] = False
        result["detail"] = f"缺少 chapter_{chapter:03d}.json 合同"
        result["fix"] = "运行 story-system 生成本章合同"
    return result


def _check_entity_name_consistency(state: dict) -> dict:
    """检查实体名是否有一字之差的疑似笔误（如 洪/鸿）。"""
    result = {
        "name": "entity_name_consistency",
        "passed": True,
        "severity": "warning",
        "detail": "",
        "fix": "",
    }
    entities = state.get("entities") or {}
    if not isinstance(entities, dict) or len(entities) < 2:
        return result

    names = [n for n in entities if isinstance(n, str) and len(n) >= 2]
    suspicious = []
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            if len(a) != len(b):
                continue
            diffs = sum(1 for ca, cb in zip(a, b) if ca != cb)
            if diffs == 1:
                suspicious.append(f"{a} ↔ {b}")

    if suspicious:
        result["passed"] = False
        result["detail"] = f"疑似笔误的相似实体名: {', '.join(suspicious)}"
        result["fix"] = "确认是否为同一实体，统一名称；若为不同实体，可忽略"
    return result


def _safe_int(value) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="结构自检（写前阻断）")
    parser.add_argument("--project-root", required=True, help="项目根目录")
    parser.add_argument("--chapter", type=int, required=True, help="目标章节号")
    parser.add_argument("--format", choices=["json", "text"], default="json", help="输出格式")
    args = parser.parse_args()

    project_root = Path(args.project_root).expanduser().resolve()
    result = run_checks(project_root, args.chapter)

    if args.format == "json":
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        status = "全部通过" if result["passed"] else "存在阻断问题"
        print(f"第{result['chapter']}章 结构自检: {status}")
        for c in result["checks"]:
            icon = "PASS" if c["passed"] else "FAIL"
            print(f"  {icon} [{c['severity']}] {c['name']}")
            if not c["passed"]:
                print(f"         {c['detail']}")
                print(f"      -> {c['fix']}")

    raise SystemExit(0 if result["passed"] else 1)


if __name__ == "__main__":
    try:
        from runtime_compat import enable_windows_utf8_stdio
    except ImportError:  # 直跑 data_modules/*.py：scripts/ 不在 sys.path
        import sys as _sys, pathlib as _pathlib
        _sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[1]))
        from runtime_compat import enable_windows_utf8_stdio
    enable_windows_utf8_stdio()
    main()
