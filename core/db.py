"""Shared database configuration and serialized schema startup."""

import os
from functools import lru_cache
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import event, text
from sqlalchemy.engine import URL, Engine, make_url
from sqlalchemy.exc import ArgumentError
from sqlmodel import create_engine

from core.config import DEFAULT_DATA_PATH


def database_url() -> URL:
    configured = os.getenv("DATABASE_URL")
    if configured:
        try:
            url = make_url(configured)
        except ArgumentError:
            raise ValueError("DATABASE_URL is not a valid SQLAlchemy URL") from None
    else:
        data_path = (
            Path(os.getenv("DATA_PATH") or DEFAULT_DATA_PATH).expanduser().resolve()
        )
        url = URL.create("sqlite", database=str(data_path / "sure-sync.db"))

    if url.drivername in {"postgres", "postgresql"}:
        url = url.set(drivername="postgresql+psycopg")
    if url.drivername not in {"sqlite", "sqlite+pysqlite", "postgresql+psycopg"}:
        raise ValueError("DATABASE_URL must specify SQLite or PostgreSQL with psycopg")
    return url


@lru_cache
def _engine_for(url: URL) -> Engine:
    if url.get_backend_name() == "postgresql":
        try:
            return create_engine(url, pool_pre_ping=True)
        except ModuleNotFoundError as exc:
            if exc.name != "psycopg":
                raise
            raise RuntimeError(
                "For PostgreSQL, install the postgres extra or requirements-postgres.lock"
            ) from exc

    if url.database and url.database != ":memory:":
        Path(url.database).parent.mkdir(parents=True, exist_ok=True)

    engine = create_engine(url, connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def set_pragmas(connection, _record):
        cursor = connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=10000")
        finally:
            cursor.close()

    return engine


def get_engine() -> Engine:
    return _engine_for(database_url())


def init_db() -> None:
    """Upgrade in place; never call create_all or purge history on startup."""
    config = Config()
    config.set_main_option(
        "script_location", str(Path(__file__).with_name("migrations"))
    )

    engine = get_engine()
    with engine.begin() as connection:
        if engine.dialect.name == "sqlite":
            # Serialize worker/web startup, including migration table creation.
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        else:
            connection.execute(text("SELECT pg_advisory_xact_lock(7358221489231701)"))

        config.attributes["connection"] = connection
        command.upgrade(config, "head")


if __name__ == "__main__":
    init_db()
