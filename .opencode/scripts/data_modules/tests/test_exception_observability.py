"""静默异常处理必须有显式标记（2026-12-21 审查 CODE-2）。

只针对**宽泛异常 + 真正什么都不做**的 handler（`except Exception` /
`except BaseException` / 裸 `except`，且函数体仅 `pass` / `continue`）。
`except (TypeError, ValueError): continue` 这类窄捕获是正常控制流，不在此列。
`except Exception: pass` 会把失败伪装成成功，是排查黑洞的头号来源；
有意的静默（例如“备份失败不掩盖原始错误”）必须写成：

    except Exception:  # noqa: silent - 备份失败不应掩盖原始错误
        pass

带日志、重新抛出或返回错误结构的 handler 不在本测试范围内。
"""
from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
SOURCE_ROOT = REPO_ROOT / ".opencode" / "scripts" / "data_modules"

#: 允许的显式静默标记（写在 handler 覆盖的任意一行里）
SILENT_MARKER = "noqa: silent"


def _production_files():
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        if "tests" in path.parts:
            continue
        yield path


def _silent_handlers(tree: ast.AST):
    for node in ast.walk(tree):
        if not isinstance(node, ast.ExceptHandler):
            continue
        if not _is_broad(node.type):
            continue
        if len(node.body) == 1 and isinstance(node.body[0], (ast.Pass, ast.Continue)):
            yield node


def _is_broad(exc_type) -> bool:
    """裸 except、Exception、BaseException（含元组里包含它们的写法）。"""
    if exc_type is None:
        return True
    names = []
    if isinstance(exc_type, ast.Name):
        names = [exc_type.id]
    elif isinstance(exc_type, ast.Tuple):
        names = [e.id for e in exc_type.elts if isinstance(e, ast.Name)]
    return bool({"Exception", "BaseException"} & set(names))


def test_silent_handlers_are_annotated():
    offenders = []
    for path in _production_files():
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=str(path))
        lines = text.splitlines()
        for node in _silent_handlers(tree):
            end = node.end_lineno or node.lineno
            segment = "\n".join(lines[node.lineno - 1:end])
            if SILENT_MARKER not in segment:
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{node.lineno}")

    assert not offenders, (
        "以下 except 分支静默吞掉了异常，且没有 `# noqa: silent - 原因` 标记：\n  "
        + "\n  ".join(offenders)
    )
