"""Regression for #42: default timestamps insert on current SQLModel as naive UTC."""

import os
import uuid
import warnings
from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, make_url, text
from sqlmodel import Session, select

from core import db
from core.helpers.clock import to_naive_utc, utc_now
from core.models.account import Account
from core.models.account_sync import AccountSync
from core.models.transaction_db import Transaction as TransactionDb
from core.services import account_mapping, account_service, transaction_service


@pytest.fixture
def engine(monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("DATA_PATH", str(tmp_path))
    db.init_db()
    engine = db.get_engine()
    yield engine
    engine.dispose()


def _close_to_now(value: datetime) -> bool:
    return value.tzinfo is None and abs(value - utc_now()) < timedelta(minutes=1)


def test_utc_now_is_naive_utc():
    now = utc_now()
    assert now.tzinfo is None
    assert abs(now - datetime.now(UTC).replace(tzinfo=None)) < timedelta(seconds=5)


def test_to_naive_utc_converts_offsets():
    aware = datetime(2026, 12, 6, 3, 0, tzinfo=timezone(timedelta(hours=-5)))
    assert to_naive_utc(aware) == datetime(2026, 12, 6, 8, 0)
    naive = datetime(2026, 12, 6, 8, 0)
    assert to_naive_utc(naive) is naive


def test_every_model_inserts_with_default_timestamps(engine):
    with warnings.catch_warnings():
        # datetime.utcnow() is deprecated since 3.12; defaults must not use it.
        warnings.filterwarnings("error", message=".*utcnow.*")
        with Session(engine) as session:
            account = Account(
                sure_account_id="synthetic-sure",
                bank_name="Example Bank",
                account_id="000000001",
                account_name="Example Checking",
            )
            session.add(account)
            session.commit()
            session.refresh(account)
            session.add(AccountSync(account_id=account.id))
            session.add(
                TransactionDb(
                    account_id=account.id,
                    date="2026-12-01",
                    description="Example Cafe",
                    amount="5.00",
                    currency="USD",
                    nature="expense",
                )
            )
            session.commit()

    with Session(engine) as session:
        account = session.exec(select(Account)).one()
        sync = session.exec(select(AccountSync)).one()
        txn = session.exec(select(TransactionDb)).one()
        for value in (
            account.created_at,
            account.updated_at,
            sync.created_at,
            sync.last_synced_at,
            txn.created_at,
        ):
            assert _close_to_now(value)


def test_sync_timestamp_update_uses_naive_utc(engine):
    with Session(engine) as session:
        account = Account(
            sure_account_id="synthetic-sure",
            bank_name="Example Bank",
            account_id="000000002",
            account_name="Example Savings",
        )
        session.add(account)
        session.commit()
        session.refresh(account)
        account_id = account.id
    with warnings.catch_warnings():
        warnings.filterwarnings("error", message=".*utcnow.*")
        account_service.upsert_account_sync(account_id)
        account_service.upsert_account_sync(account_id)
    with Session(engine) as session:
        assert _close_to_now(session.exec(select(AccountSync)).one().last_synced_at)


def test_aware_filter_bound_is_compared_as_utc():
    assert transaction_service.parse_dt("2026-12-06T03:00:00-05:00") == datetime(
        2026, 12, 6, 8, 0
    )


@pytest.fixture
def postgres_non_utc(monkeypatch):
    postgres_url = os.getenv("SURE_SYNC_TEST_POSTGRES_URL")
    if not postgres_url:
        pytest.skip("requires the URL of a disposable PostgreSQL test database")
    # Use a throwaway schema so the shared test database stays empty for the
    # migration tests that require one.
    schema = f"tz_{uuid.uuid4().hex[:12]}"
    admin = create_engine(postgres_url)
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    url = make_url(postgres_url).update_query_dict(
        {"options": f"-csearch_path={schema}"}
    )
    monkeypatch.setenv("DATABASE_URL", url.render_as_string(hide_password=False))
    # libpq applies PGTZ as the session time zone: the case #42/#65 guards.
    monkeypatch.setenv("PGTZ", "America/New_York")
    db._engine_for.cache_clear()
    try:
        db.init_db()
        engine = db.get_engine()
        with engine.connect() as connection:
            assert connection.scalar(text("SHOW TimeZone")) == "America/New_York"
            assert connection.scalar(text("SELECT current_schema()")) == schema
        yield engine
        engine.dispose()
    finally:
        db._engine_for.cache_clear()
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def test_postgres_non_utc_session_keeps_mapping_times_in_utc(postgres_non_utc):
    account_id = f"synthetic-{uuid.uuid4().hex[:12]}"
    fields = {
        "bank_id": "000000000",
        "account_id": account_id,
        "sure_account_id": "synthetic-sure",
        "bank_name": "Example Bank",
        "account_name": "Example Checking",
    }
    _, created = account_mapping.upsert_mapping(**fields)
    assert created
    _, created = account_mapping.upsert_mapping(**fields)
    assert not created

    with postgres_non_utc.connect() as connection:
        stored = connection.execute(
            text("SELECT created_at, updated_at FROM account WHERE account_id = :a"),
            {"a": account_id},
        ).one()
    # The wall-clock value in the naive column is UTC, not New York time.
    for value in stored:
        assert _close_to_now(value)
    mapping = account_mapping.find_mapping("000000000", account_id)
    assert _close_to_now(mapping.created_at)
    assert _close_to_now(mapping.updated_at)
    assert mapping.updated_at >= mapping.created_at
