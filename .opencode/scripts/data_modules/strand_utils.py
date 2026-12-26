#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Strand（叙事线）组合解析。

合同里的 ``strand`` 可以是单值（``Quest``）或组合（``Quest + Constellation``，
依次为 dominant 与次要 strand）。此前多处代码把整串当单值做集合成员判断，
组合值落到「未知」分支——结果整章被跳过（issue #39：``strand_tracker`` 不记录
混合章，数章后被 ``check-structural`` 误报 constellation 超限）。

本模块是唯一的解析入口：

- :func:`parse_strands` —— 规范化后的列表，第一个是 dominant，保序去重；
- :func:`dominant_strand` —— 仅取 dominant；
- :func:`canonical_strand` —— 规范化标签（``"quest+constellation"``），
  用于写入 tracker / 合同比较 / 状态展示。
"""
from __future__ import annotations

import re
from typing import Any

#: 中英文别名 → 三种规范 strand 之一。
STRAND_ALIASES: dict[str, str] = {
    "quest": "quest",
    "主线": "quest",
    "任务线": "quest",
    "探索": "quest",
    "冒险": "quest",
    "fire": "fire",
    "感情线": "fire",
    "情感线": "fire",
    "爱情线": "fire",
    "关系线": "fire",
    "constellation": "constellation",
    "世界观": "constellation",
    "世界观线": "constellation",
    "群像": "constellation",
    "设定揭示": "constellation",
}

#: 合法的规范 strand（保持声明顺序：主 → 次）。
VALID_STRANDS: tuple[str, ...] = ("quest", "fire", "constellation")

#: 组合分隔符：`+` / `＋` / `/` / `&` / `、` / `,` / `，` / `;` / `；` / `|` /
#: `and` / `和` / `与`。别名里不含这些字符，拆分安全。
_SPLIT_RE = re.compile(r"[+＋/&、,，;；|]|\band\b|[和与]")
#: 括号里的注释（如「次要」「主」）去掉后再匹配别名。
_PAREN_RE = re.compile(r"[（(][^）)]*[）)]")


def parse_strands(value: Any) -> list[str]:
    """把任意输入解析为规范 strand 列表（保序去重，忽略未知片段）。

    支持字符串（``"Quest + Constellation"``、``"主线/世界观"``）、列表/元组。
    无法解析时返回空列表。
    """
    if value is None:
        return []
    if isinstance(value, (list, tuple, set, frozenset)):
        out: list[str] = []
        for item in value:
            for strand in parse_strands(item):
                if strand not in out:
                    out.append(strand)
        return out
    text = str(value).strip()
    if not text:
        return []
    text = _PAREN_RE.sub(" ", text)
    out = []
    for token in _SPLIT_RE.split(text):
        key = token.strip().strip("`'\" ").lower()
        canonical = STRAND_ALIASES.get(key)
        if canonical and canonical not in out:
            out.append(canonical)
    return out


def dominant_strand(value: Any) -> str:
    """组合里排在第一个的合法 strand；无合法值时返回空串。"""
    strands = parse_strands(value)
    return strands[0] if strands else ""


def canonical_strand(value: Any) -> str:
    """规范化标签：单值是 ``quest``，组合是 ``quest+constellation``。"""
    return "+".join(parse_strands(value))


def is_valid_strand(value: Any) -> bool:
    """是否包含至少一个合法 strand（组合也算）。"""
    return bool(parse_strands(value))
