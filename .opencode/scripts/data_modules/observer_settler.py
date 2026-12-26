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
    from .strand_utils import canonical_strand
    from .story_event_schema import StoryEvent
except ImportError:
    # __main__ fallback — add parent dir to path for sibling imports
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from data_modules.entity_index_utils import flatten_entities  # noqa: F811
    from runtime_compat import enable_windows_utf8_stdio  # noqa: F811
    from strand_utils import canonical_strand  # noqa: F811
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


#: 括号/引号配对表：切分自由文本时不能把引号内的逗号、括号内的冒号当成分隔符。
#: 真实 raw facts 的关系行是
#: `- 陈升（entity_id: chen_sheng）↔ 沈知夏（entity_id: shen_zhixia）：…`，
#: 旧正则的 `(.+?)` 会停在括号里的第一个冒号，把 `to_entity` 切碎成
#: `沈知夏（entity_id`（issue #33 复测仍失败的直接原因）。
_STATE_OPENERS = {
    "「": "」", "『": "』", "“": "”", "‘": "’", "《": "》",
    "（": "）", "(": ")", "【": "】", "[": "]", "〔": "〕",
}


def _scan_top_level(text: str, matcher):
    """返回第一个「不在括号/引号内部」且满足 matcher 的字符下标；没有则 -1。"""
    stack: list[str] = []
    for idx, ch in enumerate(text):
        if stack and ch == stack[-1]:
            stack.pop()
            continue
        if ch == '"':
            if stack and stack[-1] == '"':
                stack.pop()
            else:
                stack.append('"')
            continue
        if not stack and matcher(ch):
            return idx
        if ch in _STATE_OPENERS:
            stack.append(_STATE_OPENERS[ch])
    return -1


def _split_state_clauses(text: str) -> list[str]:
    """按逗号/分号/句号/问叹号/换行切分自由文本，保留引号与括号内部内容。"""
    clauses: list[str] = []
    buf: list[str] = []
    stack: list[str] = []
    for ch in str(text or ""):
        if stack and ch == stack[-1]:
            stack.pop()
            buf.append(ch)
            continue
        if ch == '"':
            if stack and stack[-1] == '"':
                stack.pop()
            else:
                stack.append('"')
            buf.append(ch)
            continue
        if not stack and ch in "，,；;。！!？?\n":
            part = "".join(buf).strip()
            if part:
                clauses.append(part)
            buf = []
            continue
        buf.append(ch)
        if ch in _STATE_OPENERS:
            stack.append(_STATE_OPENERS[ch])
    tail = "".join(buf).strip()
    if tail:
        clauses.append(tail)
    return clauses


def _clean_state_value(value: str) -> str:
    text = str(value or "").strip().strip("，,；;。 \t\r\n")
    quote_pairs = (("“", "”"), ("「", "」"), ("『", "』"), ("‘", "’"), ('"', '"'), ("'", "'"))
    changed = True
    while changed and text:
        changed = False
        for left, right in quote_pairs:
            if len(text) >= 2 and text.startswith(left) and text.endswith(right):
                text = text[len(left):-len(right)].strip()
                changed = True
                break
    return text


_STATE_FIELD_PREFIXES = (
    "额外奖励", "额外获得", "当前", "新的", "奖励", "获得", "获发", "扣除", "消耗", "增加", "减少",
)
_COLON_FIELD_STOPWORDS = {"说", "问", "答", "喊", "道", "告诉", "写道", "强调", "补充", "他说", "她说"}
_TRANSITION_VERBS = (
    "变为|变成|转为|改为|提升为|提升至|突破至|突破到|晋升为|晋升至|升至|升级为|降为|降为|下降到|降至"
)
_TRANSITION_RE = re.compile(
    r"^(?P<field>[\u4e00-\u9fffA-Za-z_]{0,8}?)从(?P<old>[^，,；;。]{1,20}?)"
    r"(?:" + _TRANSITION_VERBS + r")(?P<new>.{1,40})$"
)
_BREAKTHROUGH_RE = re.compile(
    r"^(?P<prefix>.{0,12}?)(?:突破到|突破至|晋升为|晋升至|升至|达到)(?P<value>.{1,30})$"
)
_COLON_RE = re.compile(
    r"^(?P<field>[\u4e00-\u9fffA-Za-z_「」·]{1,12}?)\s*[：:]\s*(?P<value>.+)$"
)
_NUMERIC_DELTA_RE = re.compile(
    r"(?P<field>[\u4e00-\u9fff]{1,10}?)\s*"
    r"(?P<op>增加|减少|提升|下降|上涨|下跌|加|减|[+＋\-−])\s*(?:了|至|到)?\s*"
    r"(?P<num>\d+(?:\.\d+)?)\s*"
    r"(?P<unit>%|点|次|个|颗|枚|份|晚|天|年|月|日|段|章|页|行|字|条|位|层|级|成|倍|"
    r"小时|分钟|斤|公斤|米|里)?\s*$"
)
#: 数值迁移：`好评值 655 → 855`、`寿命 24 年 → 23 年`。
#: observer 常在力量突破段列出「不是突破」的数值变化并加【…】注解，
#: 旧实现整行丢弃（issue #37）。
_ARROW_TRANSITION_RE = re.compile(
    r"(?P<field>[\u4e00-\u9fffA-Za-z_]{1,12}?)\s*[：:]?\s*"
    r"(?P<old>[+\-−]?\d+(?:\.\d+)?\s*[\u4e00-\u9fff%]{0,3}?)\s*"
    r"(?:→|->|⇒|➜|➔)\s*"
    r"(?P<new>[+\-−]?\d+(?:\.\d+)?\s*[\u4e00-\u9fff%]{0,3})"
)
#: 行尾注解：`（周结算本周 +200）`、`【数值变化，不是力量突破】`
_TRAILING_NOTE_RE = re.compile(r"(?:[（(][^（）()]*[）)]|【[^】]*】)\s*$")
_REMAINING_RE = re.compile(
    r"^(?:「(?P<prefix>[^」]{1,16})」\s*[，,]?\s*)?"
    r"(?P<field>[\u4e00-\u9fffA-Za-z_]{0,12}?)\s*"
    r"(?P<rem>剩余次数|剩余数量|剩余名额|剩余|还剩|余量|可用次数)\s*"
    r"(?:为|是|[:：])?\s*"
    r"(?P<value>\d+(?:\s*/\s*\d+)?|[零〇一二两三四五六七八九十]+|归零|清零)\s*"
    r"(?:次|个)?\s*$"
)
_REMAINING_TIMES_RE = re.compile(
    r"^(?:「(?P<prefix>[^」]{1,16})」\s*[，,]?\s*)?"
    r"(?P<field>[\u4e00-\u9fffA-Za-z_]{0,12}?)\s*(?:剩余|还剩|余)\s*"
    r"(?P<value>\d+)\s*(?:次|个|枚|颗|份)\s*$"
)
_ASSESS_RE = re.compile(
    r"(?P<field>评定|评级|考核|考评|检验|审核|鉴定|测试|评定结果|考核结果|检验结果|审核结果|鉴定结果)"
    r"(?:结果)?\s*(?:为|是|[:：])?\s*"
    r"(?P<value>(?:合格|不合格|通过|未通过|优秀|良好|及格|达标|不达标|录用|淘汰|待定|留观|见习)"
    r"[^，,；;。]{0,20})$"
)
_STANDALONE_STATUS_RE = re.compile(
    r"^(?P<value>(?:合格|不合格|通过|未通过|留观|待定|达标|不达标))"
    r"(?:[（(](?P<detail>[^）)]{0,12})[）)])?$"
)
_STATUS_LABEL_RE = re.compile(
    r"(?P<field>状态|身份|等级|境界|修为|职业|职位|阵营|称号|所在位置|位置|所在地|伤势|情绪|心情|关系|阶段|进度)"
    r"\s*(?:为|是|变为|转为|提升为|升为|降为|改为|[:：])\s*"
    r"(?P<value>[^，,；;。]{1,30})$"
)
_ITEM_GRANT_RE = re.compile(
    r"(?:获得|获发|获颁|获批|领取|发放|奖励|授予|取得|拿到|得到)(?:了)?\s*"
    r"[「“\"']?(?P<value>(?:\d+(?:\.\d+)?|[一二两三四五六七八九十]+)\s*"
    r"(?:晚|天|日|年|个月|次|个)?\s*[「“\"']?"
    r"[^，,；;。\s\"'”」]{1,14}?(?:通行签|通行证|签证|签注|资格证|证件|凭证|令牌|资格|卡|券|证|签|令|道具|物品))"
)
_NUMERIC_ITEM_RE = re.compile(
    r"(?P<value>\d+(?:\.\d+)?\s*(?:晚|天|日|年|次|个)\s*[「“\"']?"
    r"[^，,；;。\s\"'”」]{0,12}?(?:通行签|通行证|签证|签注|资格证|证件|凭证))"
)


def _strip_field_prefix(field: str) -> str:
    text = str(field or "").strip().strip("「」 ")
    changed = True
    while changed:
        changed = False
        for prefix in _STATE_FIELD_PREFIXES:
            if text.startswith(prefix) and len(text) - len(prefix) >= 2:
                text = text[len(prefix):]
                changed = True
                break
    return text.strip()


_COLON_FIELD_SUFFIXES = (
    "状态", "等级", "评定", "评级", "身份", "称号", "职业", "职位", "位置", "地点",
    "伤势", "情绪", "心情", "好感", "好感度", "好评值", "积分", "余额", "次数",
    "奖励", "惩罚", "阶段", "进度", "阵营", "关系", "境界", "修为", "实力", "战力",
    "通行证", "通行签", "签证", "资格", "权限", "持有", "物品", "道具", "目标",
    "结果", "结论", "数值", "属性", "状态变化", "情绪转变",
)


def _valid_colon_field(field: str) -> bool:
    text = str(field or "").strip()
    if not text or len(text) > 12 or text in _COLON_FIELD_STOPWORDS:
        return False
    if len(text) <= 6:
        return True
    return any(text.endswith(suffix) for suffix in _COLON_FIELD_SUFFIXES)


def _normalize_chinese_count(value: str) -> str:
    text = str(value or "").strip()
    if text in ("归零", "清零"):
        return "0"
    mapping = {
        "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
        "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
    }
    if text in mapping:
        return str(mapping[text])
    if text.isdigit():
        return text
    return text


def _parse_clause_changes(clause: str, depth: int = 0) -> list[dict]:
    """解析单个分句里的结构化状态变化；一个分句可能包含多条（如奖励+计数）。"""
    text = str(clause or "").strip().strip("，,；;。 \t")
    if not text:
        return []
    changes: list[dict] = []

    def add(change: dict | None) -> None:
        if not change:
            return
        field = str(change.get("field") or "").strip()
        new_val = change.get("new")
        if not field or new_val is None or str(new_val).strip() == "":
            return
        normalized = {"field": field, "new": str(new_val).strip()}
        if change.get("old") is not None and str(change.get("old")).strip() != "":
            normalized["old"] = str(change.get("old")).strip()
        if any(
            item["field"] == normalized["field"] and item["new"] == normalized["new"]
            for item in changes
        ):
            return
        changes.append(normalized)

    # 0) 数值迁移 `X 655 → 855（备注）【备注】`：先剥注解再匹配箭头。
    stripped = text
    while True:
        reduced = _TRAILING_NOTE_RE.sub("", stripped).strip()
        if reduced == stripped:
            break
        stripped = reduced
    m = _ARROW_TRANSITION_RE.search(stripped)
    if m:
        field = _strip_field_prefix(m.group("field"))
        old_val = m.group("old").strip()
        new_val = m.group("new").strip()
        if field and old_val and new_val:
            add({"field": field, "old": old_val, "new": new_val})

    # 1) 「境界从斗者变为斗师」——字段最多 8 字，旧/新值长度受限，避免在长散文里
    #    把「用上午从炎烈处…变为…」误当成状态变化（真实 raw facts 实测）。
    m = _TRANSITION_RE.match(text)
    if m:
        field = _strip_field_prefix(m.group("field")) or "状态"
        old_val = _clean_state_value(m.group("old"))
        new_val = _clean_state_value(m.group("new"))
        if old_val and new_val:
            add({"field": field, "old": old_val, "new": new_val})

    # 2) 「突破到斗师」/「晋升为斗师」——无旧值
    m = _BREAKTHROUGH_RE.match(text)
    if m:
        value = _clean_state_value(m.group("value"))
        if value:
            add({"field": "状态", "new": value})

    # 3) 「「迟到豁免」剩余次数 0」/「剩余次数归零」
    m = _REMAINING_RE.match(text)
    if not m:
        m = _REMAINING_TIMES_RE.match(text)
    if m:
        prefix = (m.group("prefix") or "").strip()
        field = (m.group("field") or "").strip().strip("「」 ")
        rem = m.groupdict().get("rem", "剩余次数") or "剩余次数"
        if prefix and field:
            field_name = f"{prefix}.{field}{rem}"
        elif prefix:
            field_name = f"{prefix}.{rem}"
        elif field:
            field_name = f"{field}{rem}"
        else:
            field_name = rem
        add({"field": field_name, "new": _normalize_chinese_count(m.group("value"))})

    # 4) 「好评值 +3」/「好感度提升2点」——只认中文字段名，避免把芯片D-14当增量。
    m = _NUMERIC_DELTA_RE.search(text)
    if m:
        field = _strip_field_prefix(m.group("field"))
        op = m.group("op")
        num = m.group("num")
        unit = m.group("unit") or ""
        sign = "-" if op in ("减少", "下降", "下跌", "减", "-", "−") else "+"
        if field and len(field) <= 10:
            add({"field": field, "new": f"{sign}{num}{unit}"})

    # 5) 「获发3晚通行签」/「3 晚通行签」
    m = _ITEM_GRANT_RE.search(text) or _NUMERIC_ITEM_RE.search(text)
    if m:
        value = _clean_state_value(m.group("value"))
        cleaned_for_parse = re.sub(r"\s+", "", value)
        noun_match = re.match(
            r"^(?:\d+(?:\.\d+)?|[一二两三四五六七八九十]+)(?:晚|天|日|年|个月|次|个)?([\u4e00-\u9fff]{1,10})$",
            cleaned_for_parse,
        )
        noun = noun_match.group(1) if noun_match else "获得"
        add({"field": noun, "new": value})

    # 6) 「检验合格（留观）」/「评定为见习一星」/「考核未通过」
    m = _ASSESS_RE.search(text)
    if m:
        add({"field": m.group("field").strip(), "new": _clean_state_value(m.group("value"))})

    # 6b) 整个分句就是「合格（留观）」这类状态值
    m = _STANDALONE_STATUS_RE.match(text)
    if m:
        value = m.group("value")
        detail = (m.group("detail") or "").strip()
        add({"field": "状态", "new": f"{value}（{detail}）" if detail else value})

    # 7) 「状态转为合格（留观）」/「身份：…」等标签+系动词
    m = _STATUS_LABEL_RE.search(text)
    if m:
        add({"field": m.group("field").strip(), "new": _clean_state_value(m.group("value"))})

    # 8) 「评定：见习一星」/「奖励：好评值 +3」——冒号结构；值本身若是数值变化，
    #    递归解析出真正字段（好评值/+3），外层类别（奖励）也保留。
    m = _COLON_RE.match(text)
    if m:
        field = m.group("field").strip()
        value = _clean_state_value(m.group("value"))
        if _valid_colon_field(field) and value and len(value) <= 80:
            add({"field": field, "new": value})
            if depth < 1:
                for nested in _parse_clause_changes(value, depth + 1):
                    add(nested)

    return changes


def _parse_state_changes(desc: str) -> list[dict]:
    """把一段状态描述拆成结构化变化列表（按分句+句式识别）。

    旧实现只对整段做三种锚定正则：真实 raw facts 的状态描述常是
    `评定为见习一星；奖励好评值+3；获发3晚通行签` 这种多分句/多事实自由文本，
    整段匹配失败 → ``state_deltas`` 为空（issue #33 复测第 34 章 0 条）。
    这里逐分句解析，并允许多条变化共存。
    """
    text = str(desc or "").strip()
    if not text:
        return []
    # 「迟到豁免」，剩余次数 0：逗号只是修饰停顿，不能把前缀和计数切开
    text = re.sub(r"「([^」]{1,16})」\s*[，,]\s*(?=(?:剩余|还剩))", r"「\1」", text)
    results: list[dict] = []
    for clause in _split_state_clauses(text):
        for change in _parse_clause_changes(clause):
            if any(
                item.get("field") == change.get("field") and item.get("new") == change.get("new")
                for item in results
            ):
                continue
            results.append(change)
            if len(results) >= 8:
                return results
    return results


def _parse_state_change(desc: str) -> dict[str, str]:
    """兼容入口：返回第一条结构化状态变化；拆不出返回 ``{}``。"""
    changes = _parse_state_changes(desc)
    return dict(changes[0]) if changes else {}


def _extract_character_state_changes(lines: list[str], known: dict[str, dict], chapter: int) -> list[dict]:
    events: list[dict] = []
    for line in lines:
        parsed = _split_entity_and_desc(line)
        if parsed:
            name, eid_raw, desc = parsed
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
            # 能解析出结构就补上 field/old/new——否则下游 state writer 会跳过这条；
            # 同一行里的多条变化放 state_changes 供 settle 逐条产出 delta。
            changes = _parse_state_changes(desc)
            if changes:
                payload.update(changes[0])
                payload["state_changes"] = changes
            events.append({
                "event_id": f"evt-ch{chapter:03d}-state-{len(events):03d}",
                "chapter": chapter,
                "event_type": "character_state_changed",
                "subject": eid,
                "payload": payload,
            })
    return events


#: 关系箭头变体。除常见 ↔/⇄/→ 外，观察者偶发输出 ⇋/⇌/⟷。
_REL_ARROWS = "↔⇄→⇋⇌⟷"
_REL_TRANSITION_RE = re.compile(r"(?:关系)?从(.+?)(?:变为|变成|升级为|转为|改为)(.+)")
_REL_ENTITY_ID_RE = re.compile(r"entity_id\s*[：:]\s*([^，,；;）)]+)")


def _strip_list_marker(line: str) -> str:
    return re.sub(r"^(?:[-*•+]\s+|\d+[.、)]\s+)", "", str(line or "").strip())


def _split_entity_and_desc(line: str) -> tuple[str, str, str] | None:
    """拆 `- 实体引用：描述`。

    实体引用兼容 `名字`、`名字（entity_id: x）` 以及真实 raw facts 里的
    `名字（新出场，类型：角色，entity_id: 未知）`——旧正则只认最窄的
    `（entity_id: …）`，遇到带备注的括号就整行失配或把 `类型` 当实体名。
    """
    body = _strip_list_marker(line)
    if not body:
        return None
    colon_idx = _scan_top_level(body, lambda ch: ch in ("：", ":"))
    if colon_idx < 0:
        return None
    left = body[:colon_idx].strip()
    desc = body[colon_idx + 1:].strip()
    if not left or not desc:
        return None
    match = re.match(r"^(?P<name>[^（(]+?)\s*(?:[（(](?P<note>[^）)]*)[）)])?\s*$", left)
    name = (match.group("name") if match else left).strip().strip("`* ")
    note = (match.group("note") or "") if match else ""
    eid_raw = ""
    id_match = _REL_ENTITY_ID_RE.search(note)
    if id_match:
        eid_raw = _split_entity_id_segment(id_match.group(1).strip())
    return name, eid_raw, desc


def _clean_entity_name_ref(raw: str) -> str:
    """从 `名字（entity_id: xxx，备注）` 这样的引用里取显示名。"""
    text = str(raw or "").strip().strip("`* ")
    match = re.match(r"^(?P<name>[^（(]+?)\s*[（(][^）)]*[）)]\s*$", text)
    return (match.group("name") if match else text).strip().strip("`* ")


def _parse_entity_reference(raw: str, known: dict[str, dict]) -> str:
    """解析关系一侧的实体引用。

    真实 observer 输出会给双方都带括号标注：
    `陈升（entity_id: chen_sheng）↔ 沈知夏（entity_id: shen_zhixia）`。
    旧实现把整段带括号文本丢给 `_resolve_entity`，结果 from/to 全是脏字符串、
    entity_deltas 里的实体永远匹配不上索引（issue #33 复测）。
    """
    text = str(raw or "").strip().strip("`* ")
    if not text:
        return ""
    if text in known or _find_entities_by_name(text, known):
        return _resolve_entity(text, known)
    match = re.match(r"^(?P<name>[^（(]+?)\s*[（(](?P<note>[^）)]*)[）)]\s*$", text)
    if match:
        name = match.group("name").strip().strip("`* ")
        note = match.group("note")
        id_match = _REL_ENTITY_ID_RE.search(note)
        if id_match:
            eid_raw = _split_entity_id_segment(id_match.group(1).strip())
            if eid_raw and eid_raw not in ("未知", "新", "新/未知"):
                return _resolve_entity(eid_raw, known)
        if name:
            return _resolve_entity(name, known)
    return _resolve_entity(text, known)


def _split_relationship_line(line: str) -> tuple[str, str, str] | None:
    """拆 `- A ↔ B：描述`；箭头与首个顶层冒号都必须避开括号内部。"""
    body = _strip_list_marker(line)
    if not body:
        return None
    arrow_idx = _scan_top_level(body, lambda ch: ch in _REL_ARROWS)
    if arrow_idx < 0:
        return None
    left = body[:arrow_idx].strip()
    rest = body[arrow_idx + 1:].strip()
    colon_idx = _scan_top_level(rest, lambda ch: ch in ("：", ":"))
    if colon_idx < 0:
        return None
    right = rest[:colon_idx].strip()
    desc = rest[colon_idx + 1:].strip()
    if not left or not right or not desc:
        return None
    return left, right, desc


def _relationship_type_from_text(desc: str) -> str:
    """从自由描述里取一个关系类型。

    旧实现要求描述**必须以「关系从X变为Y」开头**，于是 observer 实际写出的
    `李速 ↔ 老陈：从“…”变为“…”` 与 `李速 ↔ 马德彪：新识；…` 全部落进
    `unparsed_lines`，关系一条都进不了投影（issue #33）。
    """
    match = _REL_TRANSITION_RE.search(desc)
    if match:
        tail = re.split(r"[。；;\n]", match.group(2), maxsplit=1)[0].strip()
        # 去掉句尾括号补充（「威慑与被威慑」（展示能力后…））
        tail = re.sub(r"[（(][^（）()]*[）)]$", "", tail).strip()
        tail = _clean_state_value(tail)
        if tail:
            return tail[:40]
    # 退化路径：取首个分句（「新识；站长按住他手腕…」→「新识」）
    for part in re.split(r"[；;，,。！!？?]", desc):
        candidate = part.strip()
        if candidate:
            return candidate[:20]
    return ""


def _extract_relationships(lines: list[str], known: dict[str, dict], chapter: int) -> list[dict]:
    events: list[dict] = []
    for line in lines:
        parts = _split_relationship_line(line)
        if not parts:
            continue
        left, right, desc = parts
        from_entity = _parse_entity_reference(left, known)
        to_entity = _parse_entity_reference(right, known)
        if not from_entity or not to_entity:
            continue
        rel_type = _relationship_type_from_text(desc)
        if not rel_type:
            continue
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
        parsed = _split_entity_and_desc(line)
        if not parsed:
            continue
        name, eid_raw, desc = parsed
        eid = (
            _resolve_entity(name, known)
            if not eid_raw or eid_raw in ("未知", "新")
            else _resolve_entity(eid_raw, known)
        )
        m = re.match(r"^从(.+?)(?:突破至|突破到|晋升至|晋升为|升至)(.+)$", desc)
        if m:
            old_realm, new_realm = m.groups()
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
            continue
        # 不是突破：observer 有时把「数值/排名/钱财变化」也列在力量突破段，
        # 并注明【不是力量突破】。这些是真实状态变化，不能整行丢弃
        # （issue #37）。按角色状态变化解析，取不到结构才放弃。
        changes = _parse_state_changes(desc)
        if changes:
            payload: dict = {
                "entity_id": eid,
                "entity_name": name.strip(),
                "description": desc,
                "state_changes": changes,
            }
            payload.update(changes[0])
            events.append({
                "event_id": f"evt-ch{chapter:03d}-power-{len(events):03d}",
                "chapter": chapter,
                "event_type": "character_state_changed",
                "subject": eid,
                "payload": payload,
            })
    return events


def _extract_entity_creations(lines: list[str], known: dict[str, dict], chapter: int) -> list[dict]:
    events: list[dict] = []
    for line in lines:
        parsed = _split_entity_and_desc(line)
        if not parsed:
            continue
        name, eid_raw, _desc = parsed
        type_match = re.search(r"类型\s*[：:]\s*([^，,）)（(]+)", line)
        if not type_match:
            continue
        etype = type_match.group(1).strip()
        # 真实 observer 常写 `entity_id: 新/未知` 或 `未知/新`
        eid = (
            name.strip()
            if eid_raw.strip() in ("", "新", "未知", "新/未知", "未知/新")
            else eid_raw.strip()
        )
        events.append({
            "event_id": f"evt-ch{chapter:03d}-entity-{len(events):03d}",
            "chapter": chapter,
            "event_type": "entity_created",
            "subject": eid,
            "payload": {
                "entity_id": eid,
                "entity_type": etype,
                "entity_name": name.strip(),
            },
        })
    return events


def _extract_artifact_acquisitions(lines: list[str], known: dict[str, dict], chapter: int) -> list[dict]:
    events: list[dict] = []
    for line in lines:
        parsed = _split_entity_and_desc(line)
        if not parsed:
            continue
        item_name, eid_raw, desc = parsed
        eid = _resolve_entity(eid_raw, known) if eid_raw and eid_raw not in ("未知", "新") else item_name.strip()
        # 真实 raw facts 的写法远多于「被X获得/使用」：持有/展示/捡起/交给/抛还/
        # 取出/握持/由X搓好…。旧正则要求字面「获得/使用」，整节几乎全落进
        # unparsed_lines。这里从描述里提取首个行为主体（取不到则留空）。
        owner = ""
        owner_match = re.search(
            r"(?:被|由)(?P<owner>[^，,；;。]{1,40}?)(?P<verb>获得|持有|使用|取得|捡起|拿起|收下|"
            r"携带|佩戴|搓好|交给|抛还|拿来|取出|握持|放在|推到|饮用|推开|展示)",
            desc,
        )
        if owner_match:
            owner = _parse_entity_reference(owner_match.group("owner"), known)
        events.append({
            "event_id": f"evt-ch{chapter:03d}-artifact-{len(events):03d}",
            "chapter": chapter,
            "event_type": "artifact_obtained",
            "subject": eid,
            "payload": {
                "artifact_id": eid,
                "name": item_name.strip(),
                "owner": owner,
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
    parts = _split_relationship_line(line)
    if parts:
        for side in parts[:2]:
            # `陈升（entity_id: chen_sheng）` -> `陈升`，否则同名歧义检测
            # 永远拿带标注的整串去比 known 里的显示名，必然查不到。
            cleaned = _clean_entity_name_ref(side)
            if cleaned:
                names.append(cleaned)
    return [n for n in dict.fromkeys(names) if n]


def _is_empty_section_note(line: str) -> bool:
    """判断「本章无力量突破」这类占位说明行——不是解析失败，不该计入 unparsed。"""
    text = _strip_list_marker(line).strip()
    if not text:
        return True
    if re.match(r"^[（(]?\s*(?:本章)?\s*(?:无|没有|未|暂无|不适用|本章未)", text):
        return True
    if text.startswith(("（", "(")) and text.endswith(("）", ")")) and any(
        marker in text for marker in ("本章", "无", "未")
    ):
        return True
    return False


def _consumed_line_count(heading: str, produced: list[dict]) -> int:
    """估算某个 section 里"被成功解析"的行数。

    提取器是「逐行尝试 `re.match`，成功就 append 一条事件」的形态，
    正常情况下 1 行 → ≤1 事件。所以取 `len(produced)` 作为已消费行数
    的下界估计：未解析行数 ≈ 总行数 - 产出数。

    这对告警足够（不会漏报，可能在"一行产生多事件"的提取器上少报），
    而且不需要改动 9 个提取器的签名。
    """
    return len(produced)


def _load_contract_dominant_strand(project_root: Path, chapter: int) -> str:
    """从章节合同读取 strand，返回规范化标签（支持 `Quest + Constellation` 组合）。

    issue #39：此前只接受单值，组合值返回空串 → 投影不记录该章 → 数章后
    `check-structural` 误报 constellation 超限。组合返回 `quest+constellation`，
    由状态投影解析出主/次 strand（主在前）。
    """
    chapters_dir = project_root / ".story-system" / "chapters"
    for pattern in (f"chapter_{chapter:03d}.json", f"chapter_{chapter:04d}.json"):
        path = chapters_dir / pattern
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        containers = [data]
        for key in ("chapter_directive", "chapter_meta", "contracts", "meta", "chapter_contract"):
            value = data.get(key)
            if isinstance(value, dict):
                containers.append(value)
        for container in containers:
            for key in ("dominant_strand", "strand"):
                candidate = canonical_strand(container.get(key))
                if candidate:
                    return candidate
    return ""


def _build_fallback_summary(events: list[dict], entities_appeared: list[dict], chapter: int) -> str:
    """settler 已接管 extraction_result 生成，但 summary_text 此前恒为空。

    data-agent 默认流程只产出 fulfillment/disambiguation（5.1c 明写「不重新提取事实」），
    所以 scenes/summary_text/dominant_strand 不可能再由它补全。这里用已接受事件生成
    一个确定性兜底摘要，让 summary/index/vector 投影与 RAG 摘要块至少非空。
    """
    snippets: list[str] = []
    for evt in events:
        event_type = str(evt.get("event_type") or "")
        payload = evt.get("payload") if isinstance(evt.get("payload"), dict) else {}
        subject = str(evt.get("subject") or "").strip()
        raw = ""
        if event_type in ("character_state_changed", "relationship_changed"):
            raw = str(payload.get("description") or "")
        elif event_type == "power_breakthrough":
            old_realm = str(payload.get("old_realm") or "").strip()
            new_realm = str(payload.get("new_realm") or "").strip()
            if new_realm:
                raw = f"{payload.get('entity_name') or subject}{('从' + old_realm) if old_realm else ''}突破至{new_realm}"
        elif event_type in ("world_rule_revealed", "world_rule_broken"):
            raw = str(payload.get("description") or "")
        elif event_type in ("open_loop_created", "open_loop_closed"):
            raw = str(payload.get("content") or payload.get("description") or "")
        elif event_type in ("promise_created", "promise_paid_off", "artifact_obtained", "entity_created"):
            raw = str(payload.get("description") or payload.get("name") or payload.get("entity_name") or "")
        if not raw:
            continue
        snippet = re.split(r"[；;。\n]", raw.strip(), maxsplit=1)[0].strip()
        if snippet:
            snippet = snippet[:80]
            if snippet not in snippets:
                snippets.append(snippet)
        if len(snippets) >= 5:
            break
    if not snippets and events:
        names = [str(evt.get("subject") or "").strip() for evt in events]
        names = [name for name in dict.fromkeys(names) if name][:5]
        if names:
            snippets.append("涉及：" + "、".join(names))
    return "；".join(snippets)[:400]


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

        # 逐行探测该行是否会被本段提取器接受。旧实现用「总行数 - 产出数」
        # 后从尾部截取，只要中间有一行失配，报出来的「未解析行」就整体错位，
        # 会把其实已解析的关系行列进未解析日志（issue #33 复测因此误判）。
        for line in lines:
            if _is_empty_section_note(line):
                continue
            if heading in _NEEDS_KNOWN:
                single = extractor([line], known, chapter)
            else:
                single = extractor([line], chapter)
            if not single:
                unparsed_lines.append(line)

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
            # settler 从自由文本解析出的多分句变化（state_changes）逐条产出 delta；
            # 只有旧格式/power_breakthrough 才走下面的单条兼容分支。
            changes = payload.get("state_changes")
            if isinstance(changes, list) and changes:
                for change in changes:
                    if not isinstance(change, dict):
                        continue
                    change_field = str(change.get("field") or "").strip()
                    change_new = change.get("new")
                    if not subject or not change_field or change_new is None:
                        continue
                    if str(change_new).strip() == "":
                        continue
                    state_deltas.append({
                        "entity_id": subject,
                        "field": change_field,
                        "old": change.get("old"),
                        "new": change_new,
                        "reason": event_type,
                        "chapter": evt.get("chapter"),
                    })
                continue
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

    summary_text = _build_fallback_summary(validated, entities_appeared, chapter)
    scenes: list[dict] = []
    if validated and summary_text:
        end_line = 0
        try:
            from chapter_paths import find_chapter_file
            chapter_file = find_chapter_file(project_root, chapter)
            if chapter_file is not None:
                end_line = len(chapter_file.read_text(encoding="utf-8").splitlines())
        except Exception:
            end_line = 0
        scenes.append({
            "index": 1,
            "scene_index": 1,
            "start_line": 1 if end_line else 0,
            "end_line": end_line,
            "location": "",
            "summary": summary_text[:200],
            "characters": [item["id"] for item in entities_appeared if item.get("id")][:10],
        })

    result = {
        "accepted_events": validated,
        "state_deltas": state_deltas,
        "entity_deltas": entity_deltas,
        "entities_appeared": entities_appeared,
        # data-agent 默认流程只产出 fulfillment/disambiguation，以下字段由 settler
        # 提供确定性兜底（issue #33 复测：scenes/summary_text/dominant_strand 持续为空）。
        "scenes": scenes,
        "chapter_meta": {},
        "dominant_strand": _load_contract_dominant_strand(project_root, chapter),
        "summary_text": summary_text,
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
