import importlib.util
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text
from sqlmodel import Session, select

import core.db
from core.db import database_url, get_engine, init_db
from core.models.account import Account
from core.models.transaction_db import Transaction as TransactionDb
from core.services.account_service import create_account, get_accounts

HEAD = "0004_import_delivery_result"
# Legacy REAL amounts as the pre-#3 worker stored them (float(Decimal)), and
# the text revision 0002 must produce for each: the shortest form that
# round-trips to the stored double.
LEGACY_AMOUNTS = [
    (5.1, "5.1"),
    (-12.34, "-12.34"),
    (0.0, "0"),
    (-0.0, "0"),
    (0.0001, "0.0001"),
    (12345678901.2345, "12345678901.2345"),
    (999999999999999.0, "999999999999999"),
    # Two pairs of distinct doubles that 15-significant-digit rounding would
    # have collapsed onto the same text; each must keep its own value.
    (0.1 + 0.2, "0.30000000000000004"),
    (0.3, "0.3"),
    (1234567.8900000001, "1234567.8900000001"),
    (1234567.89, "1234567.89"),
]
COLLIDING_PAIRS = [(0.1 + 0.2, 0.3), (1234567.8900000001, 1234567.89)]


def load_0002():
    path = (
        Path(core.db.__file__).with_name("migrations")
        / "versions"
        / "0002_exact_transaction_amount.py"
    )
    spec = importlib.util.spec_from_file_location("migration_0002", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def migrate(direction, revision):
    """Run Alembic like init_db(), but to an explicit revision."""
    config = Config()
    config.set_main_option(
        "script_location", str(Path(core.db.__file__).with_name("migrations"))
    )
    with get_engine().begin() as connection:
        config.attributes["connection"] = connection
        getattr(command, direction)(config, revision)


def insert_legacy_amounts(connection):
    for index, (value, _expected) in enumerate(LEGACY_AMOUNTS, start=100):
        connection.execute(
            text(
                'INSERT INTO "transaction" (id, account_id, date, description, '
                "amount, currency, nature, is_successful, is_duplicate, "
                "created_at) VALUES (:id, 5, '2024-01-01', 'Synthetic', :amount, "
                "'USD', 'expense', true, false, '2024-01-01 00:00:00')"
            ),
            {"id": index, "amount": value},
        )


def assert_exact_amounts(engine):
    expected = [want for _value, want in LEGACY_AMOUNTS]
    with engine.connect() as connection:
        assert (
            connection.scalar(text("SELECT version_num FROM alembic_version")) == HEAD
        )
        stored = (
            connection.execute(
                text('SELECT amount FROM "transaction" WHERE id >= 100 ORDER BY id')
            )
            .scalars()
            .all()
        )
    assert stored == expected
    assert all(isinstance(value, str) for value in stored)
    # Lossless with respect to the legacy double, so distinct values stay
    # distinct.
    assert [float(v) for v in stored] == [v for v, _want in LEGACY_AMOUNTS]
    assert len(set(stored)) == len(set(v for v, _want in LEGACY_AMOUNTS))
    with Session(engine) as session:
        rows = session.exec(
            select(TransactionDb)
            .where(TransactionDb.id >= 100)
            .order_by(TransactionDb.id)
        ).all()
    assert [row.amount_decimal for row in rows] == [Decimal(v) for v in expected]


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
    fixture = Path(__file__).with_name("fixtures") / "database_legacy.sql"
    with sqlite3.connect(tmp_path / "sure-sync.db") as legacy_connection:
        legacy_connection.executescript(fixture.read_text(encoding="utf-8"))
    legacy_connection.close()

    init_db()
    init_db()

    with get_engine().connect() as connection:
        assert (
            connection.scalar(text("SELECT version_num FROM alembic_version")) == HEAD
        )
        assert connection.scalar(text("SELECT count(*) FROM account")) == 1
        assert connection.scalar(text("SELECT count(*) FROM accountsync")) == 1
        assert connection.scalar(text('SELECT amount FROM "transaction"')) == "12.34"
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    assert get_accounts()[0].bank_name == "Synthetic Bank"


def test_default_sqlite_url_preserves_existing_app_directory(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DATA_PATH", raising=False)
    assert database_url().database == "/app/data/sure-sync.db"


def test_fresh_sqlite_serializes_startup(monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("DATA_PATH", str(tmp_path / "data"))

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

    migrate("upgrade", "0001_baseline")
    with engine.begin() as connection:
        insert_legacy_amounts(connection)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: init_db(), range(2)))

    assert_exact_amounts(engine)
    migrate("downgrade", "0001_baseline")
    with engine.connect() as connection:
        assert connection.execute(
            text('SELECT amount FROM "transaction" WHERE id >= 100 ORDER BY id')
        ).scalars().all() == [float(want) for _value, want in LEGACY_AMOUNTS]
    init_db()
    assert_exact_amounts(engine)

    assert create_account(account())
    assert get_accounts()[0].account_id == "example"
    with engine.connect() as connection:
        assert (
            connection.scalar(text("SELECT version_num FROM alembic_version")) == HEAD
        )


def test_sqlite_real_amounts_become_exact_text_and_downgrade(monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("DATA_PATH", str(tmp_path))
    migrate("upgrade", "0001_baseline")
    engine = get_engine()
    with engine.begin() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT type FROM pragma_table_info('transaction') WHERE name = 'amount'"
            ).scalar()
            == "FLOAT"
        )
        insert_legacy_amounts(connection)

    init_db()
    assert_exact_amounts(engine)
    with engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT type FROM pragma_table_info('transaction') WHERE name = 'amount'"
            ).scalar()
            == "VARCHAR"
        )
        assert connection.exec_driver_sql(
            'SELECT DISTINCT typeof(amount) FROM "transaction"'
        ).scalars().all() == ["text"]

    migrate("downgrade", "0001_baseline")
    with engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT type FROM pragma_table_info('transaction') WHERE name = 'amount'"
            ).scalar()
            == "FLOAT"
        )
        assert connection.execute(
            text('SELECT amount FROM "transaction" ORDER BY id')
        ).scalars().all() == [float(want) for _value, want in LEGACY_AMOUNTS]

    # Upgrading again after a rollback is idempotent.
    init_db()
    assert_exact_amounts(engine)


def test_colliding_pairs_are_distinct_doubles_that_collide_at_15_digits():
    for first, second in COLLIDING_PAIRS:
        assert first != second
        assert format(first, ".15g") == format(second, ".15g")


def test_legacy_conversion_round_trips_and_passes_null_through():
    migration = load_0002()
    assert migration.legacy_float_to_text(None) is None
    for value, want in LEGACY_AMOUNTS + [(1e-05, "0.00001"), (1e16, None)]:
        text_value = migration.legacy_float_to_text(value)
        assert "e" not in text_value.lower()
        assert float(text_value) == value
        if want is not None:
            assert text_value == want
    assert migration.round_trip_failures([(1, None, None), (2, 0.3, "0.3")]) == []
    # A 15-digit rendering of 0.1 + 0.2 would not round-trip.
    assert migration.round_trip_failures(
        [(7, 0.1 + 0.2, "0.3"), (8, 1.0, None), (9, None, "1")]
    ) == [7, 8, 9]


def test_sqlite_preflight_stops_and_names_only_row_ids(monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("DATA_PATH", str(tmp_path))
    migrate("upgrade", "0001_baseline")
    engine = get_engine()
    with engine.begin() as connection:
        insert_legacy_amounts(connection)
        # SQLite keeps non-numeric text in a REAL column as text; it cannot be
        # converted to a double, so the preflight must refuse it.
        connection.execute(
            text('UPDATE "transaction" SET amount = :bad WHERE id = 101'),
            {"bad": "secret-amount"},
        )

    with pytest.raises(RuntimeError) as excinfo:
        migrate("upgrade", "head")
    message = str(excinfo.value)
    assert "[101]" in message
    assert "secret-amount" not in message
    assert "preflight" in message

    with engine.connect() as connection:
        assert (
            connection.scalar(text("SELECT version_num FROM alembic_version"))
            == "0001_baseline"
        )
        assert (
            connection.exec_driver_sql(
                "SELECT type FROM pragma_table_info('transaction') WHERE name = 'amount'"
            ).scalar()
            == "FLOAT"
        )


def test_0004_adds_nullable_delivery_error_code_and_downgrades(monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("DATA_PATH", str(tmp_path))
    init_db()
    engine = get_engine()
    columns = {c["name"]: c for c in inspect(engine).get_columns("statement_import")}
    assert columns["delivery_error_code"]["nullable"] is True
    assert columns["delivery_error_code"]["type"].length == 64

    migrate("downgrade", "0003_import_provenance")
    assert "delivery_error_code" not in {
        c["name"] for c in inspect(get_engine()).get_columns("statement_import")
    }
    migrate("upgrade", "head")
    assert "delivery_error_code" in {
        c["name"] for c in inspect(get_engine()).get_columns("statement_import")
    }
