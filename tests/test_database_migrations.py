import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest
from sqlalchemy import inspect, text
from sqlmodel import Session, SQLModel, create_engine

from core.db import database_url, get_engine, init_db
from core.models.account import Account
from core.models.account_sync import AccountSync
from core.models.transaction_db import Transaction
from core.services.account_service import create_account, get_accounts


def account():
    return Account(
        sure_account_id="sure-fixture",
        bank_name="Synthetic Bank",
        account_id="example",
        account_name="Fixture checking",
    )


def test_legacy_sqlite_preserves_rows_on_repeated_startup(monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("DATA_PATH", str(tmp_path))
    legacy_engine = create_engine(f"sqlite:///{tmp_path / 'sure-sync.db'}")
    SQLModel.metadata.create_all(legacy_engine)
    fixture_date = datetime(2024, 1, 1)
    with Session(legacy_engine) as session:
        mapping = account()
        session.add(mapping)
        session.flush()
        session.add(AccountSync(account_id=mapping.id, last_synced_at=fixture_date))
        session.add(
            Transaction(
                account_id=mapping.id,
                date="2024-01-01",
                amount=12.34,
                currency="USD",
                nature="expense",
                description="Synthetic purchase",
            )
        )
        session.commit()
    legacy_engine.dispose()

    init_db()
    init_db()

    with get_engine().connect() as connection:
        assert (
            connection.scalar(text("SELECT version_num FROM alembic_version"))
            == "0001_baseline"
        )
        assert connection.scalar(text("SELECT count(*) FROM account")) == 1
        assert connection.scalar(text("SELECT count(*) FROM accountsync")) == 1
        assert connection.scalar(text('SELECT amount FROM "transaction"')) == 12.34
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    assert get_accounts()[0].bank_name == "Synthetic Bank"


def test_fresh_sqlite_default_serializes_startup(monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DATA_PATH", raising=False)
    monkeypatch.chdir(tmp_path)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: init_db(), range(2)))

    assert (tmp_path / "data" / "sure-sync.db").is_file()
    assert create_account(account())
    assert len(get_accounts()) == 1


def test_adoption_rejects_partial_schema_without_advancing_revision(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'partial.db'}")
    with get_engine().begin() as connection:
        connection.exec_driver_sql("CREATE TABLE account (id INTEGER PRIMARY KEY)")
        connection.exec_driver_sql("INSERT INTO account VALUES (9)")

    with pytest.raises(RuntimeError, match="do not match the baseline"):
        init_db()

    with get_engine().connect() as connection:
        assert inspect(connection).get_table_names() == ["account"]
        assert connection.exec_driver_sql("SELECT id FROM account").scalar() == 9


def test_postgres_urls_use_psycopg(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://local.test/test")
    assert database_url().drivername == "postgresql+psycopg"


def test_postgres_baseline_and_runtime_writes(monkeypatch):
    postgres_url = os.getenv("SURE_SYNC_TEST_POSTGRES_URL")
    if not postgres_url:
        pytest.skip("requires the URL of a disposable, empty PostgreSQL test database")
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    engine = get_engine()
    assert engine.dialect.name == "postgresql"
    assert not inspect(engine).get_table_names(), "test requires an empty database"

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: init_db(), range(2)))

    assert create_account(account())
    assert get_accounts()[0].account_id == "example"
    with engine.connect() as connection:
        assert (
            connection.scalar(text("SELECT version_num FROM alembic_version"))
            == "0001_baseline"
        )
