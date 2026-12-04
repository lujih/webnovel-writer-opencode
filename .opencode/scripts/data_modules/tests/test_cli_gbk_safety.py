#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CLI 在 **GBK 控制台**下不得崩。

## 为什么需要

Windows 中文环境的默认控制台编码是 cp936（GBK），而项目里大量使用 emoji
（`✅` `❌` `⚠️` `🔒`）做状态标记——这些字符在 GBK 里编不出来。

正常情况下 `runtime_compat.enable_windows_utf8_stdio()` 会在 CLI 入口把
stdout/stderr 切到 UTF-8，所以**真实使用不会崩**。但在两种场景下它会跳过：

1. `PYTEST_CURRENT_TEST` 存在时（`skip_in_pytest=True`），
2. 某些脚本直跑、根本没调用该 helper。

此时 `print("✅ ...")` 会抛 `UnicodeEncodeError`——**整个命令挂掉**，
而用户看到的只是一个 traceback，不是「这行有个字符打不出来」。

## 测什么

用 `PYTHONIOENCODING=gbk` 起子进程（子进程继承 `PYTEST_CURRENT_TEST`，
因此 helper 会跳过），逐个跑只读命令，断言不出现 `UnicodeEncodeError`。

只覆盖**只读**命令：写路径的测试需要完整项目夹具，且与本缺陷无关。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2]
CLI = SCRIPTS / "webnovel.py"


def _run_gbk(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    """在 GBK 输出编码下跑 CLI（helper 会因 PYTEST_CURRENT_TEST 而跳过）。"""
    env = {**os.environ, "PYTHONIOENCODING": "gbk"}
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(CLI), *args, "--project-root", str(cwd)],
        capture_output=True, text=True, encoding="gbk", errors="replace",
        timeout=180, env=env,
    )


def _project(tmp_path: Path) -> Path:
    (tmp_path / ".webnovel").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".webnovel" / "state.json").write_text(
        '{"schema_version": "5.1", "progress": {"current_chapter": 1, "chapter_status": {}}}',
        encoding="utf-8")
    (tmp_path / ".story-system" / "commits").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".story-system" / "events").mkdir(parents=True, exist_ok=True)
    return tmp_path


def _assert_no_encoding_crash(result: subprocess.CompletedProcess, label: str) -> None:
    combined = (result.stdout or "") + (result.stderr or "")
    assert "UnicodeEncodeError" not in combined, (
        f"`{label}` 在 GBK 控制台崩了：\n{combined[-1200:]}"
    )
    assert "codec can't encode" not in combined, (
        f"`{label}` 有字符编不进 GBK：\n{combined[-1200:]}"
    )


class TestReadOnlyCommandsSurviveGbk:
    """这些命令的输出里最容易混进 emoji——它们都必须能编进 GBK 或已被安全处理。"""

    def test_ssot_verify(self, tmp_path):
        root = _project(tmp_path)
        result = _run_gbk("ssot", "verify", cwd=root)
        _assert_no_encoding_crash(result, "ssot verify")

    def test_ssot_verify_json(self, tmp_path):
        root = _project(tmp_path)
        result = _run_gbk("ssot", "verify", "--json", cwd=root)
        _assert_no_encoding_crash(result, "ssot verify --json")

    def test_runs_log_list(self, tmp_path):
        root = _project(tmp_path)
        result = _run_gbk("run-log", "list", cwd=root)
        _assert_no_encoding_crash(result, "run-log list")

    def test_changes_audit(self, tmp_path):
        root = _project(tmp_path)
        result = _run_gbk("changes", "audit", "--limit", "5", cwd=root)
        _assert_no_encoding_crash(result, "changes audit")

    def test_canon_list(self, tmp_path):
        root = _project(tmp_path)
        result = _run_gbk("canon", "list", cwd=root)
        _assert_no_encoding_crash(result, "canon list")

    def test_status(self, tmp_path):
        root = _project(tmp_path)
        result = _run_gbk("status", cwd=root)
        _assert_no_encoding_crash(result, "status")

    def test_where(self, tmp_path):
        root = _project(tmp_path)
        result = _run_gbk("where", cwd=root)
        _assert_no_encoding_crash(result, "where")
