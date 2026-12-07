"""Exercise the read-only preview against actual durable SQLite history."""

from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import event
from sqlmodel import Session, select

from core import db
from core.models.account import Account
from core.models.provenance import StatementImport
from core.services.local_reconciliation import (
    ImportEvidence,
    preview_local_import,
    reconcile_local_import,
)
from core.services.provenance import ImportConflictError, OutOfScopeError
from core.services.reconciliation import Fingerprint, Observation, Outcome, Reason


@pytest.fixture
def local_database(monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("DATA_PATH", str(tmp_path))
    db.init_db()
    engine = db.get_engine()
    with Session(engine, expire_on_commit=False) as session:
        account = Account(
            account_id="synthetic-local-preview",
            account_name="Synthetic",
            bank_name="Example Bank",
            sure_account_id="synthetic-sure-id",
        )
        session.add(account)
        session.commit()
    try:
        yield engine, account.id
    finally:
        engine.dispose()
        db._engine_for.cache_clear()


def evidence_for(account_id, file="a", *, complete=True):
    return ImportEvidence(
        account_id=account_id,
        file_sha256=file * 64,
        source_format="csv",
        profile_name="bank-x",
        profile_version=1,
        currency="USD",
        coverage_start=date(2024, 1, 1),
        coverage_end=date(2024, 1, 31),
        coverage_complete=complete,
    )


def sample_rows(account_id, size=2):
    fingerprint = Fingerprint(
        str(account_id), "USD", date(2024, 1, 12), Decimal("-3.14"), "demo"
    )
    return [Observation(str(i), fingerprint) for i in range(size)]


def select_only(_conn, _cursor, statement, _params, _context, _executemany):
    assert statement.lstrip().upper().startswith("SELECT")


def preview_without_writes(engine, evidence, rows):
    event.listen(engine, "before_cursor_execute", select_only)
    try:
        return preview_local_import(engine, evidence, rows)
    finally:
        event.remove(engine, "before_cursor_execute", select_only)


def test_preview_matches_apply_counts_without_allocating_new_ids(local_database):
    engine, account_id = local_database
    evidence = evidence_for(account_id)
    existing_rows = sample_rows(account_id)
    baseline = reconcile_local_import(engine, evidence, existing_rows)

    incoming = replace(evidence, file_sha256="b" * 64)
    rows = sample_rows(account_id, size=3)
    preview = preview_without_writes(engine, incoming, rows)
    assert preview.import_id is None
    assert not preview.replayed
    assert (preview.new_count, preview.match_count, preview.review_count) == (1, 2, 0)
    assert preview.unconfirmed_canonical_ids == ()
    assert {
        row.canonical_id for row in preview.rows if row.outcome == Outcome.MATCH
    } == set(baseline.created_canonical_ids)
    assert [r.canonical_id for r in preview.rows if r.outcome == Outcome.NEW] == [None]

    applied = reconcile_local_import(engine, incoming, rows)
    assert len(applied.created_canonical_ids) == preview.new_count
    assert [(r.outcome, r.reason) for r in applied.rows] == [
        (r.outcome, r.reason) for r in preview.rows
    ]


def test_exact_replay_preview_recovers_rows_without_incrementing_attempts(
    local_database,
):
    engine, account_id = local_database
    evidence = evidence_for(account_id)
    rows = sample_rows(account_id)
    applied = reconcile_local_import(engine, evidence, rows)

    replay = preview_without_writes(engine, evidence, rows)
    assert replay.replayed and replay.import_id == applied.import_id
    assert replay.rows == applied.rows
    assert replay.new_count == 0
    assert replay.unconfirmed_canonical_ids is None
    with Session(engine) as session:
        assert session.exec(select(StatementImport)).one().attempt_count == 1

    with pytest.raises(ImportConflictError):
        preview_without_writes(engine, replace(evidence, profile_version=2), rows)
    with pytest.raises(ImportConflictError):
        preview_without_writes(engine, evidence, list(reversed(rows)))


def test_preview_preserves_unconfirmed_and_uncertain_reviews(local_database):
    engine, account_id = local_database
    evidence = evidence_for(account_id)
    rows = sample_rows(account_id, size=1)
    applied = reconcile_local_import(engine, evidence, rows)

    preview = preview_without_writes(engine, evidence_for(account_id, "b"), [])
    assert preview.unconfirmed_canonical_ids == applied.created_canonical_ids

    incomplete = evidence_for(account_id, "c", complete=False)
    preview = preview_without_writes(engine, incomplete, rows)
    assert preview.review_count == 1
    assert preview.new_count == 0
    (row,) = preview.rows
    assert row.reason == Reason.UNCERTAIN_COVERAGE
    assert row.canonical_id is None
    assert row.candidate_ids == applied.created_canonical_ids


def test_preview_rejects_unknown_accounts_without_creating_them(local_database):
    engine, account_id = local_database
    unknown = account_id + 1
    with pytest.raises(OutOfScopeError, match="unknown mapped local account"):
        preview_without_writes(engine, evidence_for(unknown), sample_rows(unknown))
