"""权限匹配语义本身必须是可失败测试，而不是各测试里的直觉实现。

背景（2026-12-21 审查）：
- `.opencode/opencode.json` 与 agent frontmatter 曾用 `*.story-system/events/`
  保护目录，但 V2 规则匹配**整条路径**、`*` 虽可跨 `/`，尾部 `/` 仍只等于
  目录自身，目录内文件并不命中；
- `MASTER_SETTING.json` 实际是大写，小写模式只在 Windows 上有效；
- 原 `test_agent_v2_permissions._effect_of` 用字面量相等模拟匹配，
  对以上两点完全失明。

本文件直接对官方语义与本仓库实际模式做断言。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

try:
    from .opencode_permission_semantics import resource_matches
except ImportError:  # 直接以脚本方式导入测试模块
    from opencode_permission_semantics import resource_matches

REPO_ROOT = Path(__file__).resolve().parents[4]
CONFIG = REPO_ROOT / ".opencode" / "opencode.json"

#: 每个受保护边界对应的一个真实路径样例（应为会被写到的最终文件，而不是目录）。
REPRESENTATIVE_PATHS = {
    ".webnovel/state.json": "E:/book/.webnovel/state.json",
    ".webnovel/index.db": "E:/book/.webnovel/index.db",
    ".webnovel/vectors.db": "E:/book/.webnovel/vectors.db",
    ".webnovel/memory_scratchpad.json": "E:/book/.webnovel/memory_scratchpad.json",
    ".story-system/events/": "E:/book/.story-system/events/0001.event.json",
    ".story-system/commits/": "E:/book/.story-system/commits/ch0001.json",
    ".story-system/master_setting.json": "E:/book/.story-system/MASTER_SETTING.json",
}

#: 权限规则里的资源模式（与 write-guard 的逻辑后缀一一对应）。
PERMISSION_RESOURCES = {
    ".webnovel/state.json": "*.webnovel/state.json",
    ".webnovel/index.db": "*.webnovel/index.db",
    ".webnovel/vectors.db": "*.webnovel/vectors.db",
    ".webnovel/memory_scratchpad.json": "*.webnovel/memory_scratchpad.json",
    ".story-system/events/": "*.story-system/events/*",
    ".story-system/commits/": "*.story-system/commits/*",
    ".story-system/master_setting.json": "*.story-system/MASTER_SETTING.json",
}


class TestWildcardSemantics:
    """按 /v2/docs/permissions 的规则表逐条钉住。"""

    def test_star_matches_across_slashes(self):
        assert resource_matches("*", "a/b/c.json")
        assert resource_matches("*.webnovel/state.json", "E:/book/.webnovel/state.json")

    def test_trailing_slash_is_not_a_directory_prefix(self):
        """这是 OC-1 的核心：目录模式不覆盖目录内文件。"""
        assert resource_matches("*.story-system/events/", "E:/book/.story-system/events/")
        assert not resource_matches(
            "*.story-system/events/", "E:/book/.story-system/events/0001.event.json"
        )
        assert resource_matches(
            "*.story-system/events/*", "E:/book/.story-system/events/0001.event.json"
        )

    def test_question_mark_matches_exactly_one_character(self):
        assert resource_matches("file?.md", "file1.md")
        assert not resource_matches("file?.md", "file12.md")

    def test_case_sensitivity_is_platform_dependent(self):
        pattern = "*.story-system/master_setting.json"
        path = "E:/book/.story-system/MASTER_SETTING.json"
        assert not resource_matches(pattern, path, case_sensitive=True), (
            "POSIX 上小写模式不应命中大写文件名——这正是 OC-2"
        )
        assert resource_matches(pattern, path, case_sensitive=False), (
            "Windows 上官方语义是不区分大小写"
        )
        assert resource_matches(
            "*.story-system/MASTER_SETTING.json", path, case_sensitive=True
        )


class TestRepositoryPermissionPatterns:
    """仓库里真正写下的模式必须命中真正会被写的路径。"""

    def _config_rules(self):
        text = CONFIG.read_text(encoding="utf-8")
        text = re.sub(r"^\s*//.*$", "", text, flags=re.M)
        text = re.sub(r",(\s*[}\]])", r"\1", text)
        return json.loads(text)["permissions"]

    @pytest.mark.parametrize("suffix", sorted(PERMISSION_RESOURCES))
    def test_global_config_deny_matches_real_path(self, suffix):
        resource = PERMISSION_RESOURCES[suffix]
        sample = REPRESENTATIVE_PATHS[suffix]
        rules = [
            (r["action"], r["resource"], r["effect"]) for r in self._config_rules()
        ]
        matching = [r for r in rules if r[0] == "edit" and r[1] == resource]
        assert matching, f"全局配置缺少 edit deny: {resource}"
        assert matching[-1][2] == "deny"
        assert resource_matches(resource, sample, case_sensitive=True), (
            f"模式 {resource} 匹配不到真实路径 {sample}"
        )
