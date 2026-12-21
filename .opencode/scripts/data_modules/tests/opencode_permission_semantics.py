"""OpenCode V2 权限规则的匹配语义（按官方文档实现，供测试复用）。

依据 https://opencode.ai/v2/docs/permissions ：

- 规则匹配**整条规范化路径**；
- `*` 匹配零个或多个字符，**包括 `/`**；`?` 精确匹配一个字符；其余按字面值；
- 反斜杠统一成 `/`；
- Windows 上大小写不敏感，其他平台敏感。

为什么不在每个测试里各写一套：本项目已经因为「测试自己实现了一套匹配、
和真实语义不一致」而漏掉过问题（目录规则不覆盖子文件）。
唯一定义处能保证断言与文档同步演进。
"""
from __future__ import annotations

import os
import re
from typing import Iterable


def default_case_sensitive() -> bool:
    """官方语义：Windows 不区分大小写，其他平台区分。"""
    return os.name != "nt"


def resource_matches(
    pattern: str,
    resource: str,
    case_sensitive: bool | None = None,
) -> bool:
    """按 OpenCode V2 的整路径通配语义判断 `pattern` 是否匹配 `resource`。"""
    if case_sensitive is None:
        case_sensitive = default_case_sensitive()

    pattern = str(pattern).replace("\\", "/")
    resource = str(resource).replace("\\", "/")

    regex = "^" + "".join(
        ".*" if ch == "*" else "." if ch == "?" else re.escape(ch)
        for ch in pattern
    ) + "$"
    flags = 0 if case_sensitive else re.IGNORECASE
    return re.match(regex, resource, flags) is not None


def effect_of(
    rules: Iterable[tuple[str, str, str]],
    action: str,
    resource: str = "*",
    default: str = "ask",
    case_sensitive: bool | None = None,
) -> str:
    """按「最后命中者生效」求某个 (action, resource) 的最终 effect。

    `resource="*"` 表示「任意具体资源」：只有通配规则 `*` 会命中它，
    因此可以用来回答「这个 action 总体上放不放行」。
    """
    effect = default
    for rule_action, rule_resource, rule_effect in rules:
        if rule_action not in (action, "*"):
            continue
        if not resource_matches(rule_resource, resource, case_sensitive):
            continue
        effect = rule_effect
    return effect
