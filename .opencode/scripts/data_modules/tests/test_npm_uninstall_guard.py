#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""`uninstall()` 的源码仓库守卫。

## 为什么需要

`uninstall()` 无条件删除 `cwd/.opencode/`，并在 `AGENTS.md` 与 `CLAUDE.md`
逐字节相等时把两者一起删。在**本包源码仓库根**跑一次，工具链本身就被删掉了
（书项目不受影响，但开发者的工作副本会清空）。

现有测试都在 tmp 目录里，所以从未触发——而「在仓库根误跑一次」的代价是
整个 `.opencode/` 消失。

## 测什么

1. `isSourceCheckout()` 的判据：`package.json` 的 name 精确等于本包名；
2. 该函数在真实仓库根返回 true、在普通书项目目录返回 false；
3. `uninstall()` 在删除 `.opencode/` **之前**调用了它（源码断言，防止将来被挪走）。

不跑真正的 `uninstall()`：`confirm()` 在非 TTY 下默认 false（取消），
跑了也验证不到守卫，反而要冒误删风险。
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
UNINSTALL_JS = REPO_ROOT / ".npm-package" / "src" / "commands" / "uninstall.js"
PACKAGE_NAME = "@cszx/webnovel-writer-opencode"


def _node() -> str | None:
    from shutil import which

    return which("node")


pytestmark = pytest.mark.skipif(_node() is None, reason="需要 node")


def _call_guard(path: Path) -> bool:
    """在 node 里 import 守卫函数并调用它。"""
    # 用 Path.as_uri() 而不是手工拼 "file:///"+路径：
    # Linux 上路径本身以 "/" 开头，手工拼会得到 file:////home/...（四个斜杠），
    # node 的 import() 未必容忍。as_uri() 在两种平台上都给出正确形式。
    script = (
        f"import({UNINSTALL_JS.as_uri()!r})"
        ".then(m => { process.stdout.write(String(m.isSourceCheckout(process.argv[1]))) })"
    )
    result = subprocess.run(
        [_node(), "--input-type=module", "-e", script, str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip() == "true"


class TestGuardJudgement:
    def test_detects_real_source_checkout(self):
        """真实仓库根：`.npm-package/package.json` 的 name 就是本包。

        **不假设仓库根有 package.json**——初版守卫只查根目录，于是在真实仓库里
        恒返回 false（被本测试当场抓到）；源码布局里它只在 `.npm-package/` 下。
        """
        nested = REPO_ROOT / ".npm-package" / "package.json"
        pkg = json.loads(nested.read_text(encoding="utf-8"))
        assert pkg.get("name") == PACKAGE_NAME, "前置条件：.npm-package/package.json 的 name 应是本包名"
        assert _call_guard(REPO_ROOT) is True

    def test_detects_via_root_package_json_too(self, tmp_path):
        """若将来把 package.json 提到仓库根，守卫仍然生效。"""
        (tmp_path / "package.json").write_text(
            json.dumps({"name": PACKAGE_NAME}), encoding="utf-8")
        assert _call_guard(tmp_path) is True

    def test_book_project_is_not_source_checkout(self, tmp_path):
        (tmp_path / "package.json").write_text(
            json.dumps({"name": "some-book-project"}), encoding="utf-8")
        assert _call_guard(tmp_path) is False

    def test_missing_package_json_is_not_source_checkout(self, tmp_path):
        assert _call_guard(tmp_path) is False

    def test_broken_package_json_is_not_source_checkout(self, tmp_path):
        """坏 JSON 当作「不是」：宁可放行，也不要因解析失败卡住卸载。"""
        (tmp_path / "package.json").write_text("{ not json", encoding="utf-8")
        assert _call_guard(tmp_path) is False


class TestGuardIsWiredBeforeDeletion:
    def test_guard_precedes_rmtree_of_opencode(self):
        source = UNINSTALL_JS.read_text(encoding="utf-8")
        guard_at = source.index("isSourceCheckout(cwd)")
        # `rmSync(dest` 是删除 .opencode/ 的调用点
        delete_at = source.index("rmSync(dest")
        assert guard_at < delete_at, "守卫必须在删除 .opencode/ 之前执行"

    def test_guard_is_exported(self):
        source = UNINSTALL_JS.read_text(encoding="utf-8")
        assert "export function isSourceCheckout(" in source
