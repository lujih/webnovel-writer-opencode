#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""投影产物的快照与比对（供幂等测试与 `idempotency_probe.py` 共用）。

## 为什么需要「归一化时间戳」

真书实测：一次 `projections retry` 会刷新若干时间戳列/字段
（`memory_scratchpad.meta.last_updated`、`open_loops[].updated_at`、
`vectors.db` 的 `rag_schema_meta.updated_at`）。直接比字节哈希会**永远不相等**，
把「有没有重复数据」这个真问题淹没在噪声里。

所以判据是：**归一化时间戳后**字节一致。`chapters.created_at` 不属于噪声——
它按语义首次写入后不该变，已由 `test_index_upsert_preserves_created_at`
单独钉住，不在这里豁免（豁免了就看不出篡改）。

## 排除项

- `commits/`：retry 会写 `projection_status`，这是设计意图
- `runtime/`：上下文快照，与投影无关
- `projection_log.jsonl`：每次运行追加一条，本就是日志
- `*.bak` / `*.tmp` / `*.lock` / `-wal` / `-shm`：原子写与 SQLite 的中间产物
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from pathlib import Path
from typing import Dict, FrozenSet, Iterable, List

DEFAULT_EXCLUDE_PARTS: FrozenSet[str] = frozenset({"commits", "__pycache__", "runtime"})
DEFAULT_EXCLUDE_NAMES: FrozenSet[str] = frozenset({"projection_log.jsonl"})
DEFAULT_EXCLUDE_SUFFIXES: FrozenSet[str] = frozenset({".bak", ".tmp", ".lock", "-wal", "-shm"})

#: ISO 8601（含小数秒与时区）与 SQLite datetime 两种形状
_ISO_TS = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:\d{2}|Z)?")
_SQL_TS = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")


def normalize_timestamps(data: bytes) -> bytes:
    """把时间戳字面量替换成 `<ts>`，让「仅时间戳变化」不算差异。"""
    text = data.decode("utf-8", errors="surrogateescape")
    text = _ISO_TS.sub("<ts>", text)
    text = _SQL_TS.sub("<ts>", text)
    return text.encode("utf-8", errors="surrogateescape")



def _sqlite_digest(path: Path) -> str:
    """SQLite 文件的逻辑内容哈希（`iterdump` 的规范化文本）。"""
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            dump = "\n".join(conn.iterdump())
        finally:
            conn.close()
    except sqlite3.Error:
        # 打不开就退回字节哈希：宁可误报，也不要静默跳过
        return hashlib.sha256(path.read_bytes()).hexdigest()
    return hashlib.sha256(dump.encode("utf-8")).hexdigest()


def snapshot_tree(
    root: Path,
    *,
    normalize: bool = True,
    exclude_parts: Iterable[str] | None = None,
    exclude_names: Iterable[str] | None = None,
    exclude_suffixes: Iterable[str] | None = None,
) -> Dict[str, str]:
    """返回 `{相对路径: sha256}`，覆盖 `root` 下所有参与投影的文件。"""
    parts = set(DEFAULT_EXCLUDE_PARTS if exclude_parts is None else exclude_parts)
    names = set(DEFAULT_EXCLUDE_NAMES if exclude_names is None else exclude_names)
    suffixes = set(DEFAULT_EXCLUDE_SUFFIXES if exclude_suffixes is None else exclude_suffixes)

    out: Dict[str, str] = {}
    root = Path(root)
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if any(part in parts for part in rel.split("/")):
            continue
        if path.name in names or path.suffix in suffixes:
            continue
        if path.suffix == ".db":
            # SQLite 比**逻辑内容**（iterdump），不比字节：
            # 页布局、WAL checkpoint 时机、sqlite_sequence 都会让同一数据
            # 产生不同字节，那不是「投影不幂等」。真书实测：两次 retry 的
            # index.db 字节完全一致，但在 pytest 的 WAL 环境下不同。
            out[rel] = _sqlite_digest(path)
            continue
        raw = path.read_bytes()
        out[rel] = hashlib.sha256(
            normalize_timestamps(raw) if normalize else raw
        ).hexdigest()
    return out


def diff_snapshots(before: Dict[str, str], after: Dict[str, str]) -> List[str]:
    """列出「新增 / 删除 / 内容变化」的相对路径（排序后）。"""
    return [key for key in sorted(set(before) | set(after)) if before.get(key) != after.get(key)]


def describe_diff(before: Dict[str, str], after: Dict[str, str], keys: Iterable[str]) -> List[str]:
    """把差异键转成「新增 / 删除 / 内容变化: 路径」，便于断言失败时直接读。"""
    lines: List[str] = []
    for key in keys:
        if key not in before:
            lines.append(f"新增: {key}")
        elif key not in after:
            lines.append(f"删除: {key}")
        else:
            lines.append(f"内容变化: {key}")
    return lines
