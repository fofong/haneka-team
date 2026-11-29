"""P0 Alembic 迁移框架接入反例对。"""
import sqlite3

import pytest

from haneka_team.migrate import current, downgrade, upgrade


def _tables(db):
    rows = sqlite3.connect(db).execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    ).fetchall()
    return {r[0] for r in rows}


def test_upgrade_creates_schema_and_stamps(tmp_path):
    db = str(tmp_path / "fresh.db")
    upgrade(db)
    assert {"events", "jobs"} <= _tables(db)
    assert current(db) == "0001"


def test_upgrade_is_idempotent(tmp_path):
    db = str(tmp_path / "twice.db")
    upgrade(db)
    upgrade(db)  # 反例：重复升级不得报错
    assert current(db) == "0001"


def test_upgrade_on_module_created_schema_ok(tmp_path):
    # 反例：模块内 CREATE IF NOT EXISTS 先建的库，迁移必须兼容共存
    from haneka_team.events import EventStore
    from haneka_team.jobs import JobQueue

    db = str(tmp_path / "legacy.db")
    EventStore(db).append("hello", {})
    JobQueue(db).enqueue("j", {})
    upgrade(db)
    assert current(db) == "0001"


def test_downgrade_base_removes_tables(tmp_path):
    db = str(tmp_path / "down.db")
    upgrade(db)
    downgrade(db, "base")
    assert "jobs" not in _tables(db)
    assert current(db) is None
