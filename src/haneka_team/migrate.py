"""Alembic 迁移入口（D6：迁移框架从第一天启用）。

用法：
    from haneka_team.migrate import upgrade, downgrade, current
    upgrade("/path/to/events.db")          # 升到 head
    current("/path/to/events.db")          # 当前版本
CLI：haneka-team db upgrade|current|downgrade-base
"""
from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext

ROOT = Path(__file__).resolve().parents[2]


def _config(db_path: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{Path(db_path).resolve()}")
    return cfg


def upgrade(db_path: str, revision: str = "head") -> None:
    command.upgrade(_config(db_path), revision)


def downgrade(db_path: str, revision: str = "base") -> None:
    command.downgrade(_config(db_path), revision)


def current(db_path: str) -> str | None:
    from sqlalchemy import create_engine

    engine = create_engine(f"sqlite:///{Path(db_path).resolve()}")
    with engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()
