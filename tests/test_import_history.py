"""Read model for the dashboard's recent imports."""

from datetime import date, timedelta

import pytest
from sqlalchemy import create_engine
from sqlmodel import Session, SQLModel

from core.helpers.clock import utc_now
from core.models.account import Account
from core.models.provenance import (
    CanonicalTransaction,
    Delivery,
    ImportObservation,
    StatementImport,
)
from core.services import provenance
from core.services.import_history import ImportSummary, recent_imports


@pytest.fixture
def engine():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    yield engine
    engine.dispose()


def add_import(engine, name="Checking", *, age=0, states=(), **fields):
    """An import with one canonical row per entry of ``states``.

    A state of ``None`` means no delivery row.
    """
    stamp = utc_now() - timedelta(minutes=age)
    with Session(engine) as session:
        account = Account(
            sure_account_id="s",
            bank_name="b",
            account_id=name,
            account_name=name,
        )
        session.add(account)
        session.flush()
        record = StatementImport(
            account_id=account.id,
            file_sha256="a" * 63 + str(age % 10),
            source_format="ofx",
            outcome="succeeded",
            created_at=stamp,
            updated_at=stamp,
            coverage_start=date(2026, 1, 1),
            coverage_end=date(2026, 1, 31),
            **fields,
        )
        session.add(record)
        session.flush()
        for index, state in enumerate(states):
            canonical = f"{record.id:08d}-0000-4000-8000-{index:012d}"
            session.add(
                CanonicalTransaction(
                    canonical_id=canonical,
                    account_id=account.id,
                    posted_on=date(2026, 1, 2),
                    amount="-1",
                    currency="USD",
                    description_key="x",
                )
            )
            session.flush()
            session.add(
                ImportObservation(
                    import_id=record.id,
                    row_index=index,
                    row_key=str(index),
                    posted_on=date(2026, 1, 2),
                    amount="-1",
                    currency="USD",
                    description_key="x",
                    outcome="new",
                    reason="new",
                    canonical_id=canonical,
                )
            )
            if state is not None:
                session.add(
                    Delivery(
                        canonical_id=canonical,
                        sure_account_id="s",
                        state=state,
                        external_id=canonical,
                        remote_id="r" if state == "succeeded" else None,
                    )
                )
        session.commit()
        return record.id


def test_empty(engine):
    assert recent_imports(engine) == []


def test_refused_import_counts_not_sent_and_shows_delivery_code(engine):
    import_id = add_import(engine, states=[None, None, None])
    provenance.record_delivery_result(
        engine, import_id, "sure_idempotency_unsupported:probe"
    )
    (summary,) = recent_imports(engine)
    assert isinstance(summary, ImportSummary)
    assert summary.outcome == "succeeded"
    assert summary.error_code == "sure_idempotency_unsupported:probe"
    assert summary.account_name == "Checking"
    assert (summary.rows, summary.delivered) == (3, 0)
    assert (summary.not_sent, summary.needs_review) == (3, 0)
    assert summary.coverage_start == date(2026, 1, 1)


def test_mixed_delivery_states(engine):
    add_import(engine, states=["succeeded", "succeeded", "ambiguous", "failed", None])
    (summary,) = recent_imports(engine)
    assert summary.rows == 5
    assert (summary.delivered, summary.needs_review, summary.not_sent) == (2, 2, 1)
    assert summary.error_code is None


def test_import_error_code_used_without_delivery_code(engine):
    add_import(engine, error_code="plan_error")
    (summary,) = recent_imports(engine)
    assert summary.error_code == "plan_error"
    assert summary.rows == 0


def test_newest_first_and_limit(engine):
    old = add_import(engine, "Old", age=30)
    new = add_import(engine, "New", age=1)
    mid = add_import(engine, "Mid", age=10)
    assert [s.id for s in recent_imports(engine)] == [new, mid, old]
    assert [s.id for s in recent_imports(engine, limit=2)] == [new, mid]


@pytest.mark.parametrize("limit", [0, -1, 101, True, "5", None, 2.0])
def test_limit_validation(engine, limit):
    with pytest.raises(ValueError):
        recent_imports(engine, limit=limit)


def test_record_delivery_result_rejects_unsafe_text(engine):
    import_id = add_import(engine)
    with pytest.raises(provenance.ProvenanceError):
        provenance.record_delivery_result(engine, import_id, "secret: 12.34 Payee")
    assert recent_imports(engine)[0].outcome == "succeeded"
