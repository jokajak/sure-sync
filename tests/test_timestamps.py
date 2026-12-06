"""Regression for #42: default timestamps insert on current SQLModel as naive UTC."""

import warnings
from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlmodel import Session, select

from core import db
from core.helpers.clock import to_naive_utc, utc_now
from core.models.account import Account
from core.models.account_sync import AccountSync
from core.models.transaction_db import Transaction as TransactionDb
from core.services import account_service, transaction_service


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
                    amount=5.0,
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
