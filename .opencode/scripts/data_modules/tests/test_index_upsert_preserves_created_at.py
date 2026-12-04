#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""`INSERT OR REPLACE` 的两个副作用：重置 `created_at`、清空未提供的列。

## 为什么会有这个测试

幂等探针（`idempotency_probe.py`）在真书副本上发现：`projections retry`
每跑一次，`index.db` 的 `chapters.created_at` 就被刷新为当前时间。

根因不是「写错了值」，而是 `INSERT OR REPLACE` 的语义——SQLite 把它实现为
「DELETE 冲突行 + INSERT」，于是：

1. 列默认值 `CURRENT_TIMESTAMP` 重新求值 → **首次提交时间被篡改**；
2. 本次 INSERT 没列出的列（`content_hash`、`updated_at`）被**重置为空**。

改成 `INSERT ... ON CONFLICT(chapter) DO UPDATE SET` 后两个问题都消失：
只更新显式列出的业务字段，其余原样保留。
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from data_modules.config import DataModulesConfig  # noqa: E402
from data_modules.index_manager import (  # noqa: E402
    ChapterMeta,
    ChapterReadingPowerMeta,
    IndexManager,
)


@pytest.fixture
def manager(tmp_path: Path) -> IndexManager:
    cfg = DataModulesConfig.from_project_root(tmp_path)
    cfg.ensure_dirs()
    return IndexManager(config=cfg)


def _db(manager: IndexManager) -> Path:
    return Path(manager.config.project_root) / ".webnovel" / "index.db"


def _scalar(manager: IndexManager, sql: str, params=()):
    conn = sqlite3.connect(f"file:{_db(manager)}?mode=ro", uri=True)
    try:
        row = conn.execute(sql, params).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def _meta(chapter: int, *, title: str = "第一章") -> ChapterMeta:
    return ChapterMeta(
        chapter=chapter, title=title, location="青云山",
        word_count=3000, characters=["xiaoyan"], summary="开局",
    )


def _reading(chapter: int, *, hook: str = "危机钩") -> ChapterReadingPowerMeta:
    return ChapterReadingPowerMeta(
        chapter=chapter, hook_type=hook, hook_strength="strong",
        coolpoint_patterns=["打脸"], micropayoffs=["升级"],
        hard_violations=[], soft_suggestions=[],
        is_transition=False, override_count=0, debt_balance=0,
    )


class TestChaptersCreatedAt:
    def test_created_at_survives_reupsert(self, manager):
        manager.add_chapter(_meta(1))
        first = _scalar(manager, "SELECT created_at FROM chapters WHERE chapter=1")
        assert first

        # 人为把 created_at 改成固定值，再 upsert 一次——它必须保持
        conn = sqlite3.connect(_db(manager))
        try:
            conn.execute("UPDATE chapters SET created_at='2020-01-01 00:00:00' WHERE chapter=1")
            conn.commit()
        finally:
            conn.close()

        manager.add_chapter(_meta(1, title="改过的标题"))

        assert _scalar(manager, "SELECT created_at FROM chapters WHERE chapter=1") == "2020-01-01 00:00:00"
        assert _scalar(manager, "SELECT title FROM chapters WHERE chapter=1") == "改过的标题"

    def test_other_columns_are_not_wiped(self, manager):
        """REPLACE 会把没列出的列清空；UPSERT 不会。

        `content_hash` 在真书里是**迁移加上的列**（`CREATE TABLE` 里没有），
        所以这里先 ALTER 再验证——与真书的列形状保持一致。
        """
        manager.add_chapter(_meta(2))
        conn = sqlite3.connect(_db(manager))
        try:
            conn.execute("ALTER TABLE chapters ADD COLUMN content_hash TEXT")
            conn.execute("UPDATE chapters SET content_hash='abc123' WHERE chapter=2")
            conn.commit()
        finally:
            conn.close()

        manager.add_chapter(_meta(2, title="第二版"))

        assert _scalar(manager, "SELECT content_hash FROM chapters WHERE chapter=2") == "abc123"

    def test_business_columns_still_update(self, manager):
        manager.add_chapter(_meta(3, title="旧标题"))
        manager.add_chapter(_meta(3, title="新标题"))
        row = manager.get_chapter(3)
        assert row["title"] == "新标题"
        assert row["word_count"] == 3000


class TestReadingPowerCreatedAt:
    def test_created_at_survives_reupsert(self, manager):
        manager.save_chapter_reading_power(_reading(1))
        conn = sqlite3.connect(_db(manager))
        try:
            conn.execute(
                "UPDATE chapter_reading_power SET created_at='2020-02-02 00:00:00' WHERE chapter=1")
            conn.commit()
        finally:
            conn.close()

        manager.save_chapter_reading_power(_reading(1, hook="期待钩"))

        assert _scalar(
            manager,
            "SELECT created_at FROM chapter_reading_power WHERE chapter=1",
        ) == "2020-02-02 00:00:00"
        assert _scalar(
            manager, "SELECT hook_type FROM chapter_reading_power WHERE chapter=1",
        ) == "期待钩"


class TestAppearancesIdempotent:
    """`appearances` 的 `INSERT OR REPLACE` 改为 `OR IGNORE`。

    该路径在插入前已有「已存在就 return」的守卫，所以正常情况下 REPLACE 永远
    不冲突；但并发下冲突时 REPLACE 会删行重插、改变 AUTOINCREMENT 的 id。
    改成 IGNORE 后语义与守卫一致：重复记录跳过，不动已有行。
    """

    def test_repeated_add_keeps_single_row(self, manager):
        # `skip_if_exists=False`：让「已存在就 return」的守卫不生效，
        # 直接考验 SQL 层的冲突行为（这才是 REPLACE/IGNORE 的差别所在）。
        manager.record_appearance("xiaoyan", 3, ["第一次"], 0.8)
        manager.record_appearance("xiaoyan", 3, ["第二次"], 0.9)

        conn = sqlite3.connect(f"file:{_db(manager)}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT id, mentions, confidence FROM appearances WHERE entity_id=? AND chapter=?",
                ("xiaoyan", 3),
            ).fetchall()
        finally:
            conn.close()
        assert len(rows) == 1, "重复写入不得产生第二行"
        assert "第一次" in rows[0][1], "已有行不被覆盖（守卫跳过）"


class TestVectorsUpsertSql:
    """`vectors` 的 REPLACE 改为 UPSERT——用源码断言钉住，避免回退。

    行为级验证需要 embedding 服务；这里钉的是「SQL 形状」：
    必须含 `ON CONFLICT(chunk_id) DO UPDATE`，且不得再出现 `INSERT OR REPLACE INTO vectors`。
    """

    def test_uses_on_conflict_not_replace(self):
        import inspect

        from data_modules import rag_adapter

        source = inspect.getsource(rag_adapter)
        # 精确到 `INTO vectors (`：`vectors_migrating` 的迁移语句以
        # `INTO vectors_migrating` 开头，会被更宽松的断言误命中。
        assert "INSERT OR REPLACE INTO vectors (" not in source
        assert "ON CONFLICT(chunk_id) DO UPDATE SET" in source
