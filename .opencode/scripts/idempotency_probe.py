#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""幂等探针：在**书副本**上重跑同一章的投影，比较全部产物的字节哈希。

## 为什么需要它

`test_projection_retry.py` 只验证「事件日志不重复」，其余四路产物
（state / index / summary / memory / vectors）没有字节级比对。
本探针补上这一段：同一 payload 连跑两次，看哪些文件变了。

## 实测结论（2026-12-04，真书 58 章副本）

- `state.json` / `story/*.md` / 事件日志：**幂等** ✓
- `memory_scratchpad.json` / `index.db` / `vectors.db`：**内容幂等，仅时间戳变化**
  - `meta.last_updated` 与 `open_loops[].updated_at`
  - `chapters.created_at`（**这是个 bug**：首次提交时间被每次重跑刷新）
  - `rag_schema_meta.updated_at`

所以判据必须是「**归一化时间戳后**字节一致」，直接比哈希会永远红。

## 用法

```bash
python .opencode/scripts/idempotency_probe.py <书副本目录> [章节号]
```

书副本必须由调用方准备（本脚本绝不写原书）：

```bash
cp -r <书>/.webnovel  <副本>/.webnovel
cp -r <书>/.story-system <副本>/.story-system
```

退出码：0 = 幂等；3 = 不幂等（差异写入 `.tmp/idem-result.json`）。
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_SCRIPTS_DIR))

from data_modules.chapter_commit_service import ChapterCommitService  # noqa: E402

EXCLUDE_PARTS = {"commits", "__pycache__", "runtime"}
EXCLUDE_NAMES = {"projection_log.jsonl"}
EXCLUDE_SUFFIXES = {".bak", ".tmp", ".lock", "-wal", "-shm"}

#: 时间戳归一化：ISO 8601 与 SQLite datetime 两种形状都遇到
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:\d{2}|Z)?")
_SQL = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")


def _normalize(data: bytes) -> bytes:
    """把时间戳替换成占位符，让"仅时间戳变化"不算差异。

    不这么做的后果（实测）：`memory_scratchpad.json` 的 `meta.last_updated`
    每次都变，探针会永远报"不幂等"，把真正的重复数据问题掩盖掉。
    """
    text = data.decode("utf-8", errors="surrogateescape")
    text = _ISO.sub("<ts>", text)
    text = _SQL.sub("<ts>", text)
    return text.encode("utf-8", errors="surrogateescape")


def snapshot(root: Path, *, normalize: bool = True) -> dict[str, str]:
    out: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if any(part in EXCLUDE_PARTS for part in rel.split("/")):
            continue
        if path.name in EXCLUDE_NAMES or path.suffix in EXCLUDE_SUFFIXES:
            continue
        raw = path.read_bytes()
        out[rel] = hashlib.sha256(_normalize(raw) if normalize else raw).hexdigest()
    return out


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        # 中文 docstring 在 GBK 控制台会抛 UnicodeEncodeError——用法提示不该因此崩
        try:
            print(__doc__)
        except UnicodeEncodeError:
            print("usage: idempotency_probe.py <book_copy_dir> [chapter]")
        return 2
    root = Path(argv[1]).resolve()
    chapter = int(argv[2]) if len(argv) > 2 else 1
    if not (root / ".webnovel" / "state.json").is_file():
        print(f"{root} 看起来不是书副本（缺 .webnovel/state.json）", file=sys.stderr)
        return 2

    service = ChapterCommitService(root)
    before = snapshot(root)
    print(f"基线文件数: {len(before)}（已归一化时间戳）")

    service.retry_projections(chapter)
    mid = snapshot(root)
    service.retry_projections(chapter)
    after = snapshot(root)

    def diff(a: dict[str, str], b: dict[str, str], label: str) -> list[str]:
        changes = [k for k in sorted(set(a) | set(b)) if a.get(k) != b.get(k)]
        print(f"\n[{label}] {'一致' if not changes else f'{len(changes)} 个文件变化'}")
        for key in changes[:20]:
            state = "新增" if key not in a else "删除" if key not in b else "内容变化"
            print(f"  {state}: {key}")
        if len(changes) > 20:
            print(f"  … 共 {len(changes)} 个")
        return changes

    d1 = diff(before, mid, "基线 → 第 1 次 retry")
    d2 = diff(mid, after, "第 1 次 → 第 2 次 retry（幂等判定）")
    verdict = "幂等（归一化时间戳后）" if not d2 else "不幂等"
    print(f"\n结论：{verdict}")

    out_path = _SCRIPTS_DIR.parents[1] / ".tmp" / "idem-result.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps({
        "book_copy": str(root), "chapter": chapter,
        "first_retry_changed": d1, "second_retry_changed": d2, "verdict": verdict,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if not d2 else 3


if __name__ == "__main__":
    sys.exit(main(sys.argv))
