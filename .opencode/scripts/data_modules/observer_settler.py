#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Settler: parse observer free-text output → validated StoryEvent list.

Pure Python — no LLM calls. Extracts structured events from markdown sections
via regex/keyword matching, resolves entity references against known entities,
and validates via Pydantic StoryEvent schema.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from pathlib import Path

try:
    from .entity_index_utils import flatten_entities
    from .story_event_schema import StoryEvent
except ImportError:
    # __main__ fallback — add parent dir to path for sibling imports
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from data_modules.entity_index_utils import flatten_entities  # noqa: F811
    from runtime_compat import enable_windows_utf8_stdio  # noqa: F811
    from story_event_schema import StoryEvent  # noqa: F811
else:
    from runtime_compat import enable_windows_utf8_stdio

logger = logging.getLogger(__name__)


def _load_known_entities(project_root: Path) -> dict[str, dict]:
    """Load known entities from state.json entities_v3 for disambiguation.

    返回**扁平**的 ``{entity_id: record}`` 视图：消歧逻辑只按 id / name 匹配，
    而 `entities_v3` 既可能是权威嵌套形状（类型 → id → 记录），也可能是旧
    rebuild 产出的扁平形状，两种都要能用。
    """
    state_path = project_root / ".webnovel" / "state.json"
    if not state_path.is_file():
        return {}
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        return flatten_entities(state.get("entities_v3"))
    except (OSError, ValueError):
        return {}


def _entity_display_name(info: dict) -> str:
    """取实体记录里的显示名。

    记录里两个字段并存：`canonical_name`（权威）与 `name`（旧版/部分写入方）。
    只看 `name` 会在只有 `canonical_name` 的记录上漏掉名称匹配。
    """
    return str(info.get("canonical_name") or info.get("name") or "").strip()


def _find_entities_by_name(name: str, known: dict[str, dict]) -> list[str]:
    """返回所有显示名等于 ``name`` 的实体 id（升序，保证确定性）。"""
    target = str(name or "").strip()
    if not target:
        return []
    return sorted(
        eid for eid, info in known.items()
        if isinstance(info, dict) and _entity_display_name(info) == target
    )


def _resolve_entity(name_or_id: str, known: dict[str, dict]) -> str:
    """Resolve an entity reference to its canonical entity_id.

    **同名歧义时静默取字典序最小的那个**——这是既有行为，保持向后兼容。
    需要知道"有歧义"的调用方用 `_find_entities_by_name()` 自查，或读
    `settle()` 返回的 `ambiguous_mentions`。
    """
    if name_or_id in known:
        return name_or_id
    matches = _find_entities_by_name(name_or_id, known)
    if matches:
        return matches[0]
    return name_or_id


#: 「括号内 entity_id 段」的容错匹配。
#:
#: prompt（observer-agent.md:67）明确要求「过度提取……不确定的实体可以写
#: 描述」，模型因此常在括号里补一句说明：
#:
#:     - 萧炎（entity_id: xiaoyan，置信度0.9）：突破到斗师
#:     - 萧炎（entity_id: 未知，不确定）：突破到斗师
#:
#: 旧写法 `（entity_id:\s*([^），]+?)）` 用字符类禁掉了逗号与右括号，
#: 于是模型每多写一个字，**整行就被静默丢弃**——没有日志、没有计数。
#: 这里改为「一直吃到右括号」，再由 `_split_entity_id_segment()` 把
#: 首个成分当作 id、其余当作注释丢掉。
_ENTITY_ID_SEGMENT = r'（entity_id\s*[：:]\s*(?P<eid>[^）]*?)）'


def _split_entity_id_segment(segment: str) -> str:
    """从 ``xiaoyan，置信度0.9`` 里取出 ``xiaoyan``。

    分隔符覆盖模型实际会用到的几种：中文/英文逗号、分号、空白、
    以及"（如不确定写…）"这类括号补充。
    """
    text = str(segment or "").strip()
    if not text:
        return ""
    # 先按显式分隔符切
    for sep in ("，", ",", "；", ";", "。", "\t", " "):
        if sep in text:
            text = text.split(sep, 1)[0]
            break
    return text.strip()


def _normalize_heading(heading: str) -> str:
    """Normalize heading: strip numbering prefix and whitespace."""
    # Remove leading numbering like "1. ", "2. ", "① "
    import re as _re
    return _re.sub(r'^[\d①②③④⑤⑥⑦⑧⑨⑩]+[.、]\s*', '', heading).strip()


#: observer 输出里被下游提取器消费的段落标题（去掉 # 与编号后的纯文本）。
#:
#: 这个清单有**两个**消费方，必须同源：
#:   1. `_parse_markdown_sections()`——判断 `### xxx` 这类更深标题是「真正的
#:      段落边界」还是「段落内的子条目」；
#:   2. `settle()` 的提取器映射——按标题取 section 内容。
#: 拆成两份就会出现「解析器认得、提取器不认」的静默丢数据。
KNOWN_SECTION_HEADINGS: tuple[str, ...] = (
    "角色状态变化",
    "关系变化",
    "力量突破",
    "新出场实体",
    "宝物/物品获得",
    "世界规则揭示",
    "世界规则打破",
    "对读者的承诺/伏笔",
    "伏笔创建与闭合",
)
_KNOWN_SECTION_SET = frozenset(KNOWN_SECTION_HEADINGS)

_HEADING_LINE_RE = re.compile(r'^(#{1,6})\s*(.+)$')


def _parse_markdown_sections(text: str) -> dict[str, list[str]]:
    """Parse observer output into sections keyed by heading name.

    标题处理规则（修复前只认 ``## ``，其余一律当正文）：

    - ``## X`` —— 永远开新段（observer prompt 约定的格式）；
    - ``### X`` 及更深，且 X 命中 `KNOWN_SECTION_HEADINGS` —— 也开新段。
      模型偶尔会把 ``## 角色状态变化`` 写成 ``### 角色状态变化``，不认它就
      等于整段内容静默消失；
    - ``### X`` 且 X 不在白名单 —— 视为段落内的子条目：**标题行本身丢弃**
      （此前它被 append 进上一段，于是 ``### 张三`` 这类文字会混进事件描述，
      污染写进 SSOT 的事实）；
    - 空行忽略。
    """
    sections: dict[str, list[str]] = {}
    current_heading: str | None = None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = _HEADING_LINE_RE.match(stripped)
        if match:
            level = len(match.group(1))
            title = _normalize_heading(match.group(2))
            if level == 2 or (level > 2 and title in _KNOWN_SECTION_SET):
                current_heading = title
                sections.setdefault(current_heading, [])
            # 其余深度的标题既不新建段落，也不作为正文入队
            continue
        if current_heading:
            sections[current_heading].append(stripped)
    return sections


#: 从自由文本里抽「字段 + 新值」的几条常见句式。
#:
#: 观察者的输出是**自由文本**（coverage-first，不强制 schema），所以结构只能
#: 靠句式识别。识别不出来时**仍保留 description**——拿不到 field 不等于事件
#: 不存在。
_STATE_PATTERNS: tuple[tuple["re.Pattern[str]", str], ...] = (
    # 「境界从斗者变为斗师」/「境界由斗者提升至斗师」
    (re.compile(r"(?P<field>[\u4e00-\u9fff]{1,8}?)从(?P<old>.+?)"
                r"(?:变为|变成|转为|改为|提升至|突破至|晋升至|升至)(?P<new>.+)"),
     "transition"),
    # 「突破到斗师」/「晋升为斗师」——无旧值
    (re.compile(r"^(?P<new>.+?)?(?:突破到|突破至|晋升为|晋升至|升至|达到)"
                r"(?P<value>.+)$"), "breakthrough"),
    # 「境界：斗师」
    (re.compile(r"^(?P<field>[\u4e00-\u9fff]{1,8}?)\s*[：:]\s*(?P<value>.+)$"), "colon"),
    # 「好评值 +3」/「「迟到豁免」剩余次数 0」——数值型状态变化。
    # 正文里「奖励：好评值 +3」可能已被冒号句式接住，这里兜住不带冒号、
    # 带书名号前缀或带单位（次/个/点/枚/颗/份/%）的写法。必须锚定 $：
    # 「左眼视野约 2/3 缺损」这类描述性文本不能被误判成结构字段。
    (re.compile(
        r'^(?:「(?P<prefix>[^」]{1,16})」\s*)?'
        r'(?P<field>[\u4e00-\u9fffA-Za-z_]{1,12}?)\s*'
        r'(?:[：:]\s*|\s+)?'
        r'(?P<value>[+＋\-−]?\s*\d+(?:\.\d+)?)\s*'
        r'(?P<unit>次|个|点|枚|颗|份|%)?$'), "numeric"),
)


def _parse_state_change(desc: str) -> dict[str, str]:
    """尝试把一段状态描述拆成 ``{field, old, new}``；拆不出返回 ``{}``。

    为什么需要这一步：`state_projection_writer._collect_state_deltas()` 对
    ``character_state_changed`` 只认 ``payload["field"]``，为空就 ``continue``：

        field = str(payload.get("field") or payload.get("field_path") or "").strip()
        if not field or key in seen:
            continue

    而本提取器此前只给 ``description``，于是**角色状态变化一条都进不了
    state_deltas**——实测 1 条事件提取出 0 条 delta，数据完全丢失。

    同一模块的 `_extract_power_breakthroughs()` 给了 `old_realm`/`new_realm`，
    下游还专门为它写了兼容分支。两条路待遇不同，差别只在有没有结构化字段。
    """
    text = str(desc or "").strip()
    if not text:
        return {}

    for pattern, kind in _STATE_PATTERNS:
        m = pattern.search(text)
        if not m:
            continue
        if kind == "transition":
            return {
                "field": m.group("field").strip(),
                "old": m.group("old").strip(),
                "new": m.group("new").strip(),
            }
        if kind == "breakthrough":
            value = (m.group("value") or "").strip()
            if value:
                # 无旧值时只给 new；下游会把 old 视为缺失
                return {"field": "状态", "new": value}
        elif kind == "colon":
            field = m.group("field").strip()
            value = m.group("value").strip()
            # 过滤掉「心情：沉重」这类自由描述——field 太长通常不是字段名
            if field and value and len(field) <= 6:
                return {"field": field, "new": value}
        elif kind == "numeric":
            prefix = (m.group("prefix") or "").strip()
            field = m.group("field").strip()
            value = (m.group("value") or "").strip()
            unit = (m.group("unit") or "").strip()
            # 归一全角符号与空白，便于下游按同一字段比较/锁值
            value = value.replace("＋", "+").replace("−", "-").replace(" ", "")
            value = f"{value}{unit}" if unit else value
            if prefix:
                field = f"{prefix}.{field}"
            if field and value:
                return {"field": field, "new": value}

    return {}


def _extract_character_state_changes(lines: list[str], known: dict[str, dict], chapter: int) -> list[dict]:
    events: list[dict] = []
    for line in lines:
        # entity_id 段可省略：observer 有时只写 `- 李速：评定：见习一星`。
        # 旧正则硬要求括号段，这类行会整条落进 unparsed_lines。
        m = re.match(r'- (.+?)(?:' + _ENTITY_ID_SEGMENT + r')?\s*[：:]\s*(.+)', line)
        if m:
            name, eid_raw, desc = m.groups()
            eid_raw = _split_entity_id_segment(eid_raw or "")
            eid = (
                _resolve_entity(name, known)
                if not eid_raw or eid_raw in ("未知", "新")
                else _resolve_entity(eid_raw, known)
            )
            payload: dict = {
                "entity_id": eid,
                "entity_name": name,
                "description": desc,
            }
            # 能解析出结构就补上 field/old/new——否则下游 state writer 会跳过这条
            payload.update(_parse_state_change(desc))
            events.append({
                "event_id": f"evt-ch{chapter:03d}-state-{len(events):03d}",
                "chapter": chapter,
                "event_type": "character_state_changed",
                "subject": eid,
                "payload": payload,
            })
    return events


#: 关系行的通用形状：`- A ↔ B：<描述>`。箭头也接受 `⇄` / `→`。
_REL_LINE_RE = re.compile(r"- (.+?)\s*[↔⇄→]\s*(.+?)\s*[：:]\s*(.+)$")
#: 描述里的「关系从X变为Y」/「从X变为Y」
# 「关系从X变为Y」与「从X变为Y」都要认：`关系?` 只让 `系` 可选、
# `关` 仍然必选，于是 `从…变为…` 永远匹配不上（测试当场抓到）。
_REL_TRANSITION_RE = re.compile(r"(?:关系)?从(.+?)变为(.+)")


def _relationship_type_from_text(desc: str) -> str:
    """从自由描述里取一个关系类型。

    旧实现要求描述**必须以「关系从X变为Y」开头**，于是 observer 实际写出的
    `李速 ↔ 老陈：从“…”变为“…”` 与 `李速 ↔ 马德彪：新识；…` 全部落进
    `unparsed_lines`，关系一条都进不了投影（issue #33）。
    """
    match = _REL_TRANSITION_RE.search(desc)
    if match:
        return match.group(2).strip()
    # 退化路径：取首个分句（「新识；站长按住他手腕…」→「新识」）
    for part in re.split(r"[；;，,。！!？?]", desc):
        candidate = part.strip()
        if candidate:
            return candidate[:20]
    return ""


def _extract_relationships(lines: list[str], known: dict[str, dict], chapter: int) -> list[dict]:
    events: list[dict] = []
    for line in lines:
        m = _REL_LINE_RE.match(line)
        if not m:
            continue
        a, b, desc = (group.strip() for group in m.groups())
        if not a or not b or not desc:
            continue
        rel_type = _relationship_type_from_text(desc)
        if not rel_type:
            continue
        from_entity = _resolve_entity(a, known)
        to_entity = _resolve_entity(b, known)
        events.append({
            "event_id": f"evt-ch{chapter:03d}-rel-{len(events):03d}",
            "chapter": chapter,
            "event_type": "relationship_changed",
            # subject 取「主动方」：下游 state_deltas 用它做主键
            "subject": from_entity,
            "payload": {
                "from_entity": from_entity,
                "to_entity": to_entity,
                "relationship_type": rel_type,
                "description": desc,
            },
        })
    return events


def _extract_power_breakthroughs(lines: list[str], known: dict[str, dict], chapter: int) -> list[dict]:
    events: list[dict] = []
    for line in lines:
        # 同角色状态行：entity_id 段缺失时按名字解析
        m = re.match(
            r'- (.+?)(?:' + _ENTITY_ID_SEGMENT + r')?\s*[：:]\s*从(.+?)突破至(.+)',
            line,
        )
        if m:
            name, eid_raw, old_realm, new_realm = m.groups()
            eid_raw = (eid_raw or "").strip()
            eid = (
                _resolve_entity(name, known)
                if not eid_raw or eid_raw in ("未知", "新")
                else _resolve_entity(eid_raw, known)
            )
            events.append({
                "event_id": f"evt-ch{chapter:03d}-power-{len(events):03d}",
                "chapter": chapter,
                "event_type": "power_breakthrough",
                "subject": eid,
                "payload": {
                    "entity_id": eid,
                    "entity_name": name.strip(),
                    "old_realm": old_realm.strip(),
                    "new_realm": new_realm.strip(),
                },
            })
    return events


def _extract_entity_creations(lines: list[str], known: dict[str, dict], chapter: int) -> list[dict]:
    events: list[dict] = []
    for line in lines:
        m = re.match(
            r'- (.+?)（类型[：:]\s*([^，,）]+?)[，,]\s*entity_id[：:]\s*([^）]*?)）\s*[：:]\s*(.*)',
            line,
        )
        if m:
            name, etype, eid_raw, desc = m.groups()
            eid = eid_raw.strip() if eid_raw.strip() != "新" else name.strip()
            events.append({
                "event_id": f"evt-ch{chapter:03d}-entity-{len(events):03d}",
                "chapter": chapter,
                "event_type": "entity_created",
                "subject": eid,
                "payload": {
                    "entity_id": eid,
                    "entity_type": etype.strip(),
                    "entity_name": name.strip(),
                },
            })
    return events


def _extract_artifact_acquisitions(lines: list[str], known: dict[str, dict], chapter: int) -> list[dict]:
    events: list[dict] = []
    for line in lines:
        m = re.match(r'- (.+?)' + _ENTITY_ID_SEGMENT + r'\s*[：:]\s*被(\S+?)获得/使用', line)
        if m:
            item_name, eid_raw, owner = m.groups()
            eid = eid_raw.strip() if eid_raw.strip() != "新" else item_name.strip()
            events.append({
                "event_id": f"evt-ch{chapter:03d}-artifact-{len(events):03d}",
                "chapter": chapter,
                "event_type": "artifact_obtained",
                "subject": eid,
                "payload": {
                    "artifact_id": eid,
                    "name": item_name.strip(),
                    "owner": _resolve_entity(owner.strip(), known),
                },
            })
    return events


def _extract_world_rule_revealed(lines: list[str], chapter: int) -> list[dict]:
    events: list[dict] = []
    for line in lines:
        m = re.match(r'- 新规则[：:]\s*(.+)', line)
        if m:
            desc = m.group(1).strip()
            events.append({
                "event_id": f"evt-ch{chapter:03d}-wrreveal-{len(events):03d}",
                "chapter": chapter,
                "event_type": "world_rule_revealed",
                "subject": f"rule_ch{chapter}",
                "payload": {
                    "rule_id": f"rule_ch{chapter}_{len(events):03d}",
                    "description": desc,
                },
            })
    return events


def _extract_world_rule_broken(lines: list[str], chapter: int) -> list[dict]:
    events: list[dict] = []
    for line in lines:
        m = re.match(r'- 被打破的规则[：:]\s*(.+?)[。.]\s*打破方式[：:]\s*(.+)', line)
        if m:
            rule_desc, how = m.groups()
            events.append({
                "event_id": f"evt-ch{chapter:03d}-wrbreak-{len(events):03d}",
                "chapter": chapter,
                "event_type": "world_rule_broken",
                "subject": f"rule_ch{chapter}",
                "payload": {
                    "description": rule_desc.strip(),
                    "reason": how.strip(),
                },
            })
    return events


def _extract_promises(lines: list[str], chapter: int) -> list[dict]:
    events: list[dict] = []
    for line in lines:
        m_new = re.match(r'- \[新埋设\]\s*(.+)', line)
        m_paid = re.match(r'- \[偿还\]\s*(.+)', line)
        if m_new:
            desc = m_new.group(1).strip()
            events.append({
                "event_id": f"evt-ch{chapter:03d}-promise-{len(events):03d}",
                "chapter": chapter,
                "event_type": "promise_created",
                "subject": f"promise_ch{chapter}",
                "payload": {
                    "promise_id": f"promise_ch{chapter}_{len(events):03d}",
                    "description": desc,
                },
            })
        elif m_paid:
            desc = m_paid.group(1).strip()
            events.append({
                "event_id": f"evt-ch{chapter:03d}-promise-{len(events):03d}",
                "chapter": chapter,
                "event_type": "promise_paid_off",
                "subject": f"promise_ch{chapter}",
                "payload": {
                    "description": desc,
                },
            })
    return events


def _extract_open_loops(lines: list[str], chapter: int) -> list[dict]:
    events: list[dict] = []
    for line in lines:
        m_new = re.match(r'- \[新伏笔\]\s*(.+?)（紧迫度[：:]\s*(\d+)）', line)
        m_closed = re.match(r'- \[闭合\]\s*(.+)', line)
        if m_new:
            content, urgency = m_new.groups()
            events.append({
                "event_id": f"evt-ch{chapter:03d}-loop-{len(events):03d}",
                "chapter": chapter,
                "event_type": "open_loop_created",
                "subject": f"loop_ch{chapter}",
                "payload": {
                    "content": content.strip(),
                    "urgency": int(urgency),
                },
            })
        elif m_closed:
            content = m_closed.group(1).strip()
            events.append({
                "event_id": f"evt-ch{chapter:03d}-loop-{len(events):03d}",
                "chapter": chapter,
                "event_type": "open_loop_closed",
                "subject": f"loop_ch{chapter}",
                "payload": {
                    "content": content,
                },
            })
    return events


#: 歧义项的统一置信度。必须低于 data-agent 的自动采用阈值 0.8
#: （`data-agent.md:93`：「置信度>0.8 自动采用，0.5-0.8 采用+warning，
#: <0.5 标记待人工」）。取 0.0 表示「完全无法判断」，强制走人工。
AMBIGUOUS_CONFIDENCE = 0.0


def ambiguous_to_pending(ambiguous_mentions: list[dict] | None) -> list[dict]:
    """把 `settle()` 算出的歧义转成 `disambiguation_result.pending` 条目。

    ## 为什么需要这个函数

    `settle()` 早就能检出同名歧义（`ambiguous_mentions`），但那个信号此前
    **只写不读**：它被写进 `extraction_result.json`、打一条 warning，然后
    `disambiguation_result.json` 仍由 data-agent 按 LLM 自评置信度生成。

    结果是：两个实体都叫「萧炎」时，settler 静默取字典序最小者，`pending`
    为空，提交照常通过——**错误的实体绑定被固化为事实**。

    而 `artifact_validator._policy_issues()` 对 `pending` 非空的处理是 error
    → 阻断提交（fail-closed）。也就是说：只要把歧义真的放进 `pending`，
    既有的安全策略就会生效。缺的只是这条接线。

    本函数提供**不依赖 LLM 判断**的代码通道。
    """
    if not ambiguous_mentions:
        return []

    pending: list[dict] = []
    for item in ambiguous_mentions:
        if not isinstance(item, dict):
            continue
        mention = str(item.get("mention") or "").strip()
        candidates = [str(c) for c in (item.get("candidates") or []) if str(c).strip()]
        if not mention or len(candidates) < 2:
            continue
        pending.append({
            "mention": mention,
            "candidates": candidates,
            "entity_type": str(item.get("entity_type") or ""),
            "confidence": AMBIGUOUS_CONFIDENCE,
            "reason": (
                f"「{mention}」在实体库里对应 {len(candidates)} 个同类型实体"
                f"（{'、'.join(candidates)}），无法确定指哪一个。"
                f"settler 已按字典序取第一个，请人工确认后再提交。"
            ),
            "source": "observer_settler.ambiguous_mentions",
        })
    return pending


def _collect_ambiguous_mentions(
    sections: dict[str, list[str]], known: dict[str, dict]
) -> list[dict]:
    """找出「提及命中多个同类型同名实体」的情况。

    只扫需要实体解析的 section（`角色状态变化` / `关系变化` / `力量突破` /
    `新出场实体` / `宝物/物品获得`），从每行提取可能的实体名，再用
    `_find_entities_by_name()` 查候选。

    判定规则：候选 > 1 **且** 候选的 entity_type 全相同 → 真歧义。
    跨类型同名（地点+势力）是设计支持的，不报。

    返回 ``[{"mention": 名字, "candidates": [id...], "entity_type": 类型}]``，
    去重后按提及名排序，保证输出确定。
    """
    # 从行里粗提实体名：括号前那段就是名字（各提取器的正则都以此开头）
    name_re = re.compile(r'^[-*]\s*(.+?)\s*[（(↔]')
    seen: dict[str, dict] = {}
    for heading in ("角色状态变化", "关系变化", "力量突破",
                    "新出场实体", "宝物/物品获得"):
        for line in sections.get(heading, []):
            for raw_name in _candidate_names_from_line(line, name_re):
                if raw_name in seen:
                    continue
                candidates = _find_entities_by_name(raw_name, known)
                if len(candidates) < 2:
                    continue
                types = {
                    str(known.get(eid, {}).get("entity_type") or "")
                    for eid in candidates
                }
                if len(types) != 1:
                    continue          # 跨类型同名：设计支持，不算歧义
                seen[raw_name] = {
                    "mention": raw_name,
                    "candidates": candidates,
                    "entity_type": next(iter(types)),
                }
    return [seen[k] for k in sorted(seen)]


def _candidate_names_from_line(line: str, name_re: "re.Pattern[str]") -> list[str]:
    """从一行 observer 输出里取出可能作为实体名的片段。

    `关系变化` 的行是 `A ↔ B：关系从X变为Y`，一行含两个实体，所以除了
    首个匹配，还要按 `↔` 切分再各取一段。
    """
    names: list[str] = []
    m = name_re.match(line)
    if m:
        names.append(m.group(1).strip())
    if "↔" in line:
        head = line.split("：", 1)[0].split(":", 1)[0]
        for part in head.split("↔"):
            cleaned = part.lstrip("-* ").strip()
            if cleaned:
                names.append(cleaned)
    return [n for n in names if n]


def _consumed_line_count(heading: str, produced: list[dict]) -> int:
    """估算某个 section 里"被成功解析"的行数。

    提取器是「逐行尝试 `re.match`，成功就 append 一条事件」的形态，
    正常情况下 1 行 → ≤1 事件。所以取 `len(produced)` 作为已消费行数
    的下界估计：未解析行数 ≈ 总行数 - 产出数。

    这对告警足够（不会漏报，可能在"一行产生多事件"的提取器上少报），
    而且不需要改动 9 个提取器的签名。
    """
    return len(produced)


_HEADING_EXTRACTORS: tuple[tuple[str, Any], ...] = (
    ("角色状态变化", _extract_character_state_changes),
    ("关系变化", _extract_relationships),
    ("力量突破", _extract_power_breakthroughs),
    ("新出场实体", _extract_entity_creations),
    ("宝物/物品获得", _extract_artifact_acquisitions),
    ("世界规则揭示", _extract_world_rule_revealed),
    ("世界规则打破", _extract_world_rule_broken),
    ("对读者的承诺/伏笔", _extract_promises),
    ("伏笔创建与闭合", _extract_open_loops),
)

# 两处白名单必须同源：解析器用 KNOWN_SECTION_HEADINGS 判断 `### X` 是否开新段，
# 提取器按标题取内容。少一条 ⇔ 该标题下的内容被当成子条目丢弃。
_MISSING_EXTRACTORS = _KNOWN_SECTION_SET - {h for h, _ in _HEADING_EXTRACTORS}
if _MISSING_EXTRACTORS:  # pragma: no cover - 模块加载期就该炸
    raise RuntimeError(
        "observer_settler: KNOWN_SECTION_HEADINGS 与 _HEADING_EXTRACTORS 不同源，"
        f"缺少提取器：{sorted(_MISSING_EXTRACTORS)}"
    )


def settle(raw_facts_path: Path, project_root: Path, chapter: int) -> dict:
    """Parse observer output → validated StoryEvent list."""
    text = raw_facts_path.read_text(encoding="utf-8")
    sections = _parse_markdown_sections(text)
    known = _load_known_entities(project_root)

    heading_extractors = list(_HEADING_EXTRACTORS)

    _NEEDS_KNOWN = {"角色状态变化", "关系变化", "力量突破", "新出场实体", "宝物/物品获得"}

    all_events: list[dict] = []
    # 逐 (section, 行) 统计：正则没匹配上的行必须能报出来。
    # 否则「observer 提 30 条、settler 出 3 条」在日志里看起来一切正常。
    unparsed_lines: list[str] = []
    for heading, extractor in heading_extractors:
        lines = sections.get(heading, [])
        if heading in _NEEDS_KNOWN:
            produced = extractor(lines, known, chapter)
        else:
            produced = extractor(lines, chapter)
        all_events.extend(produced)

        # 提取器只能告诉我们"产出了几条"，无法逐行对应；用计数差估算
        # 未解析行数——足够触发告警，也不会误报为 0。
        consumed = _consumed_line_count(heading, produced)
        if len(lines) > consumed:
            unparsed_lines.extend(lines[consumed:])

    # 标题不在白名单里的 section：内容会整段消失。这类最危险——
    # observer 换了措辞（或用了 prompt 没列的同义标题）就全丢。
    known_headings = {h for h, _ in heading_extractors}
    unknown_sections = {
        name: lines for name, lines in sections.items()
        if name not in known_headings and lines
    }
    if unknown_sections:
        logger.warning(
            "settler: %d 个 section 标题不在白名单里，内容已忽略：%s",
            len(unknown_sections), list(unknown_sections),
        )

    # 同名歧义：某提及命中多个**同类型**实体时，`_resolve_entity` 会静默取
    # 字典序最小的那个。跨类型同名是设计支持的（「天云宗」= 地点 + 势力），
    # 不算歧义；同类型同名才是真歧义。
    #
    # 为什么必须报出来：`data-agent.md:93` 的消歧策略是「置信度>0.8 自动采用，
    # 0.5-0.8 采用+warning，<0.5 标记待人工」。但 agent 拿到的 entity_id 已经
    # 是被静默挑好的，没有任何信号能触发这个分级——同名歧义永远走不到人工。
    ambiguous_mentions = _collect_ambiguous_mentions(sections, known)

    validated: list[dict] = []
    dropped = 0
    dropped_details: list[dict] = []
    for evt in all_events:
        try:
            validated.append(StoryEvent.model_validate(evt).model_dump())
        except Exception as exc:
            dropped += 1
            # 只数不记原因时，「为什么 22 条全被丢」无从排查（issue #33 的建议③）。
            # 记下 event_type / subject 与首行错误，供产物里按类型汇总。
            dropped_details.append({
                "event_type": str(evt.get("event_type") or "<无 event_type>"),
                "subject": str(evt.get("subject") or ""),
                "error": (str(exc).splitlines() or [exc.__class__.__name__])[0][:200],
            })
    if dropped:
        logger.warning("settler: %d/%d events dropped by Pydantic validation",
                       dropped, len(all_events))
        for item in dropped_details[:5]:
            logger.warning("  dropped %s(%s): %s",
                           item["event_type"], item["subject"], item["error"])
    if unparsed_lines:
        logger.warning(
            "settler: %d 行未能解析成事件（共 %d 行输入）：%s",
            len(unparsed_lines), sum(len(v) for v in sections.values()),
            unparsed_lines[:5],
        )

    # `entities_appeared` 必须是**对象数组**：`chapter_commit_schema.ExtractionResult`
    # 的该字段声明为 `list[dict]`，此前这里输出的是字符串数组，导致 precommit
    # 门禁每章都报 `extraction_result.entities_appeared[0] must be a JSON object`
    # 并阻断整章提交（issue #27）。
    entities_appeared: list[dict] = []
    seen_subjects: set[str] = set()
    # 本章新创建实体的类型：known 索引（提交前 state.json）里没有它们，
    # 旧逻辑因此把 entities_appeared[].type 一律写成「未知」（issue #33）。
    # 类型就在 entity_created 的 payload.entity_type 里，优先使用。
    created_entity_types: dict[str, str] = {}
    created_entity_types_by_name: dict[str, str] = {}
    for evt in validated:
        if evt.get("event_type") not in ("entity_created", "entity_updated"):
            continue
        payload = evt.get("payload") or {}
        if not isinstance(payload, dict):
            continue
        created_id = str(payload.get("entity_id") or evt.get("subject") or "").strip()
        created_name = str(payload.get("entity_name") or payload.get("name") or "").strip()
        created_type = str(payload.get("entity_type") or "").strip()
        if created_id and created_type:
            created_entity_types[created_id] = created_type
        if created_name and created_type:
            created_entity_types_by_name[created_name] = created_type
    for evt in validated:
        subject = str(evt.get("subject") or "").strip()
        if not subject or subject in seen_subjects:
            continue
        seen_subjects.add(subject)
        info = known.get(subject) or {}
        entities_appeared.append({
            "id": subject,
            # 已知实体带上类型；未知的显式写"未知"而不是猜
            "type": str(
                info.get("entity_type")
                or info.get("type")
                or created_entity_types.get(subject)
                or created_entity_types_by_name.get(subject)
                or "未知"
            ),
            "mentions": [subject],
            "confidence": 1.0,
        })

    # 从 accepted_events 提取 state_deltas 和 entity_deltas
    state_deltas = []
    entity_deltas = []
    for evt in validated:
        event_type = evt.get("event_type", "")
        payload = evt.get("payload", {})
        subject = evt.get("subject", "") or payload.get("entity_id", "")
        if event_type in ("character_state_changed", "power_breakthrough"):
            # 缺 field 时的兜底必须**按事件类型区分**：power_breakthrough 缺省
            # 就是 realm 没错，但 character_state_changed 兜底成 realm 会把一段
            # 自由文本（如 new_state="重伤"）写进 current_state["realm"]——
            # 用散文污染结构化字段，下游按枚举值比较 realm 的地方会直接失效。
            if event_type == "power_breakthrough":
                field = payload.get("field") or payload.get("field_path") or "realm"
            else:
                field = payload.get("field") or payload.get("field_path") or "state"
            old_val = (
                payload.get("old")
                or payload.get("old_value")
                or payload.get("previous_state")
                or payload.get("old_realm")
            )
            new_val = payload.get("new") or payload.get("new_value") or payload.get("new_state") or payload.get("new_realm")
            if subject and field and new_val is not None:
                state_deltas.append({
                    "entity_id": subject,
                    "field": field,
                    "old": old_val,
                    "new": new_val,
                    "reason": event_type,
                    "chapter": evt.get("chapter"),
                })
        if event_type == "relationship_changed":
            from_e = payload.get("from_entity") or subject
            to_e = payload.get("to_entity") or payload.get("to")
            rel_type = payload.get("relationship_type") or payload.get("type")
            if from_e and to_e and rel_type:
                entity_deltas.append({
                    "from_entity": from_e,
                    "to_entity": to_e,
                    "relationship_type": rel_type,
                    "description": payload.get("description", ""),
                    "chapter": evt.get("chapter"),
                })

    result = {
        "accepted_events": validated,
        "state_deltas": state_deltas,
        "entity_deltas": entity_deltas,
        "entities_appeared": entities_appeared,
        "scenes": [],       # 由 data-agent 在 Step 5.1c 补全
        "chapter_meta": {},  # 由 data-agent 在 Step 5.1c 补全
        "dominant_strand": "",  # 由 data-agent 在 Step 5.1c 补全
        "summary_text": "",    # 由 data-agent 在 Step 5.1c 补全
    }

    # 提取质量诊断：只在有问题时出现，避免给正常路径加噪声字段。
    # 三个数字回答「observer 提的东西去哪了」：
    #   unparsed_lines    —— 正则没认出来的行
    #   unknown_sections  —— 标题不在白名单、整段内容被忽略
    #   dropped_events    —— 解析出来了但过不了 StoryEvent 校验
    # 没有这三项时，settler 静默退化成"只提取到很少"是看不出来的。
    if unparsed_lines:
        result["unparsed_lines"] = unparsed_lines
    if unknown_sections:
        result["unknown_sections"] = {k: len(v) for k, v in unknown_sections.items()}
    if dropped:
        result["dropped_events"] = dropped
        by_type: dict[str, int] = {}
        for item in dropped_details:
            key = item["event_type"]
            by_type[key] = by_type.get(key, 0) + 1
        result["dropped_by_type"] = by_type
        result["dropped_details"] = dropped_details[:20]
    if ambiguous_mentions:
        result["ambiguous_mentions"] = ambiguous_mentions
        logger.warning(
            "settler: %d 个提及命中同类型同名实体，已按字典序取第一个——"
            "需人工/agent 复核：%s",
            len(ambiguous_mentions),
            [m["mention"] for m in ambiguous_mentions],
        )
    return result


def main():
    import argparse
    ap = argparse.ArgumentParser(description="Settle observer raw facts into extraction_result.json")
    ap.add_argument("--raw-facts", required=True, help="Path to observer raw_facts.txt")
    ap.add_argument("--project-root", required=True)
    ap.add_argument("--chapter", type=int, required=True)
    ap.add_argument("--output", required=True, help="Path to write extraction_result.json")
    args = ap.parse_args()

    result = settle(Path(args.raw_facts), Path(args.project_root), args.chapter)
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"settler: {len(result['accepted_events'])} events written to {args.output}")


if __name__ == "__main__":
    if sys.platform == "win32":
        enable_windows_utf8_stdio()
    main()
