"""Import provenance, canonical identities and delivery state (#5, revision 0003).

Synthetic data only. Service tests run on SQLite and, when
``SURE_SYNC_TEST_POSTGRES_URL`` is set, on PostgreSQL in a throwaway schema.
"""

import os
import uuid
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect, make_url, text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, SQLModel

import core.db
from core import db
from core.models.account import Account
from core.models.provenance import DeliveryErrorCode, DeliveryState, ImportOutcome
from core.services import local_reconciliation as local
from core.services import provenance as prov
from core.services.reconciliation import (
    Decision,
    Fingerprint,
    Observation,
    Outcome,
    Plan,
    Reason,
    plan_reconciliation,
)

HEAD = "0004_import_delivery_result"
PREVIOUS = "0002_exact_transaction_amount"
NEW_TABLES = {
    "statement_import",
    "import_observation",
    "canonical_transaction",
    "delivery",
}
SHA_A = "a" * 64
SHA_B = "b" * 64


def migrate(direction, revision):
    config = Config()
    config.set_main_option(
        "script_location", str(Path(core.db.__file__).with_name("migrations"))
    )
    with db.get_engine().begin() as connection:
        config.attributes["connection"] = connection
        getattr(command, direction)(config, revision)


def _revision(engine):
    with engine.connect() as connection:
        return connection.scalar(text("SELECT version_num FROM alembic_version"))


@pytest.fixture
def sqlite_url(monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("DATA_PATH", str(tmp_path))
    db._engine_for.cache_clear()
    yield
    db._engine_for.cache_clear()


@pytest.fixture
def postgres_url(monkeypatch):
    postgres_url = os.getenv("SURE_SYNC_TEST_POSTGRES_URL")
    if not postgres_url:
        pytest.skip("requires the URL of a disposable PostgreSQL test database")
    # Throwaway schema, as in tests/test_timestamps.py::postgres_non_utc, so the
    # shared test database stays empty for the migration tests that need it.
    schema = f"prov_{uuid.uuid4().hex[:12]}"
    admin = create_engine(postgres_url)
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    url = make_url(postgres_url).update_query_dict(
        {"options": f"-csearch_path={schema}"}
    )
    monkeypatch.setenv("DATABASE_URL", url.render_as_string(hide_password=False))
    db._engine_for.cache_clear()
    try:
        yield schema
    finally:
        db.get_engine().dispose()
        db._engine_for.cache_clear()
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


@pytest.fixture(params=["sqlite", "postgresql"])
def engine(request):
    request.getfixturevalue(
        "sqlite_url" if request.param == "sqlite" else "postgres_url"
    )
    db.init_db()
    engine = db.get_engine()
    assert engine.dialect.name == request.param
    yield engine
    engine.dispose()


def make_account(engine, suffix="1"):
    account = Account(
        sure_account_id=f"sure-synthetic-{suffix}",
        bank_name="Example Bank",
        account_id=f"synthetic-{suffix}",
        account_name="Example Checking",
    )
    with Session(engine, expire_on_commit=False) as session:
        session.add(account)
        session.commit()
    return account.id


def fp(account_id, day, amount, key, currency="USD"):
    return Fingerprint(
        account=prov.account_key(account_id),
        currency=currency,
        posted_on=date(2024, 1, day),
        amount=Decimal(amount),
        description_key=key,
    )


def obs(row_id, fingerprint, ref=None):
    return Observation(row_id=row_id, fingerprint=fingerprint, stable_ref=ref)


def record(engine, account_id, sha=SHA_A, **kwargs):
    kwargs.setdefault("source_format", "ofx")
    return prov.record_import(engine, account_id=account_id, file_sha256=sha, **kwargs)


def apply(engine, import_id, rows, plan, **kwargs):
    """Apply with the current generation and history (plan made just now)."""
    inputs = prov.planning_inputs(engine, import_id)
    return prov.apply_plan(
        engine,
        import_id,
        rows,
        plan,
        evidence_generation=inputs.evidence_generation,
        history_count=inputs.history_count,
        **kwargs,
    )


def import_and_apply(engine, account_id, sha, rows, **kwargs):
    imported, _ = record(engine, account_id, sha, **kwargs)
    inputs = prov.planning_inputs(engine, imported.id)
    plan = plan_reconciliation(rows, inputs.history, inputs.coverage)
    result = prov.apply_plan(
        engine,
        imported.id,
        rows,
        plan,
        evidence_generation=inputs.evidence_generation,
        history_count=inputs.history_count,
    )
    return result, plan


def table_count(engine, table):
    with engine.connect() as connection:
        return connection.scalar(text(f"SELECT count(*) FROM {table}"))


# ---------------------------------------------------------------- migration


def _assert_upgrade_downgrade(engine):
    migrate("upgrade", PREVIOUS)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO account (id, sure_account_id, bank_name, account_id, "
                "account_name, created_at, updated_at) VALUES (7, 'sure-x', "
                "'Example Bank', 'synthetic', 'Example', '2024-01-01 00:00:00', "
                "'2024-01-01 00:00:00')"
            )
        )
        connection.execute(
            text(
                'INSERT INTO "transaction" (id, account_id, date, description, '
                "amount, currency, nature, is_successful, is_duplicate, "
                "created_at) VALUES (1, 7, '2024-01-01', 'Synthetic', '12.34', "
                "'USD', 'expense', true, false, '2024-01-01 00:00:00')"
            )
        )

    db.init_db()
    assert _revision(engine) == HEAD
    assert NEW_TABLES <= set(inspect(engine).get_table_names())
    # The legacy transaction log is untouched and not copied into identity.
    assert table_count(engine, '"transaction"') == 1
    assert table_count(engine, "canonical_transaction") == 0

    migrate("downgrade", PREVIOUS)
    assert _revision(engine) == PREVIOUS
    assert not NEW_TABLES & set(inspect(engine).get_table_names())
    with engine.connect() as connection:
        assert (
            connection.scalar(text('SELECT amount FROM "transaction" WHERE id = 1'))
            == "12.34"
        )

    db.init_db()
    assert _revision(engine) == HEAD
    assert prov.record_import(
        engine, account_id=7, file_sha256=SHA_A, source_format="ofx"
    )[1]


def test_sqlite_upgrade_and_downgrade(sqlite_url):
    _assert_upgrade_downgrade(db.get_engine())


def test_postgres_upgrade_and_downgrade(postgres_url):
    engine = db.get_engine()
    assert engine.dialect.name == "postgresql"
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT current_schema()")) == postgres_url
    _assert_upgrade_downgrade(engine)


def test_migration_matches_models(engine):
    def include(_object, name, type_, _reflected, _compare_to):
        return type_ != "table" or name in NEW_TABLES

    with engine.connect() as connection:
        context = MigrationContext.configure(
            connection=connection,
            opts={"include_object": include, "compare_type": True},
        )
        assert compare_metadata(context, SQLModel.metadata) == []


# ------------------------------------------------------------------ imports


def test_record_import_is_idempotent_per_hash_and_account(engine):
    first = make_account(engine, "1")
    second = make_account(engine, "2")

    imported, created = record(engine, first, profile_name="bank-x", profile_version=2)
    assert created
    assert imported.outcome == ImportOutcome.PENDING
    assert imported.attempt_count == 1
    assert imported.created_at.tzinfo is None

    again, created = record(engine, first, profile_name="bank-x", profile_version=2)
    assert not created
    assert again.id == imported.id
    assert again.attempt_count == 2
    assert table_count(engine, "statement_import") == 1

    # Same bytes for another account, or other bytes, are separate imports.
    assert record(engine, second)[1]
    assert record(engine, first, SHA_B)[1]
    assert table_count(engine, "statement_import") == 3


def test_record_import_rejects_non_hash_identities(engine):
    account_id = make_account(engine)
    for bad in ("statement-2024-01.ofx", "/data/in/statement.ofx", "A" * 64, ""):
        with pytest.raises(prov.ProvenanceError):
            record(engine, account_id, bad)
    with pytest.raises(prov.ProvenanceError):
        record(engine, account_id, coverage_complete=True)
    with pytest.raises(prov.ProvenanceError):
        record(
            engine,
            account_id,
            coverage_start=date(2024, 2, 1),
            coverage_end=date(2024, 1, 1),
        )
    assert table_count(engine, "statement_import") == 0


def test_completed_import_returns_existing_and_refuses_other_metadata(engine):
    account_id = make_account(engine)
    rows = [obs("r1", fp(account_id, 1, "-5.10", "coffee"), "F1")]
    result, _ = import_and_apply(engine, account_id, SHA_A, rows)
    assert result.outcome == ImportOutcome.SUCCEEDED

    again, created = record(engine, account_id)
    assert not created
    assert again.outcome == ImportOutcome.SUCCEEDED
    assert again.attempt_count == 2
    with pytest.raises(prov.ImportConflictError):
        record(engine, account_id, profile_name="other")
    # Re-applying a completed import is refused; nothing is duplicated.
    with pytest.raises(prov.ProvenanceError):
        apply(
            engine,
            again.id,
            rows,
            plan_reconciliation(rows, prov.canonical_history(engine, account_id)),
        )
    assert table_count(engine, "import_observation") == 1
    assert table_count(engine, "canonical_transaction") == 1


def test_failed_import_is_reopened_as_pending(engine):
    account_id = make_account(engine)
    imported, _ = record(engine, account_id)
    prov.fail_import(engine, imported.id, "parse_error")
    failed = prov.get_import(engine, imported.id)
    assert failed.outcome == ImportOutcome.FAILED
    assert failed.error_code == "parse_error"
    with pytest.raises(prov.ProvenanceError):
        prov.fail_import(engine, imported.id, "parse_error")
    with pytest.raises(prov.ProvenanceError):
        prov.fail_import(engine, imported.id, "Traceback: free text")

    reopened, created = record(engine, account_id, profile_version=3)
    assert not created
    assert reopened.id == imported.id
    assert reopened.outcome == ImportOutcome.PENDING
    assert reopened.error_code is None
    assert reopened.profile_version == 3


# ------------------------------------------------------------- apply_plan


def test_apply_plan_new_match_and_review(engine):
    account_id = make_account(engine)
    first_rows = [
        obs("a", fp(account_id, 2, "-5.10", "coffee"), "FIT-1"),
        obs("b", fp(account_id, 3, "100", "salary"), "FIT-2"),
    ]
    first, plan = import_and_apply(engine, account_id, SHA_A, first_rows)
    assert [d.outcome for d in plan.decisions] == [Outcome.NEW, Outcome.NEW]
    assert first.outcome == ImportOutcome.SUCCEEDED
    assert set(first.created) == set(first.canonical_ids.values())
    for canonical_id in first.created:
        assert str(uuid.UUID(canonical_id, version=4)) == canonical_id

    history = prov.canonical_history(engine, account_id)
    assert {c.canonical_id for c in history} == set(first.created)
    coffee = next(c for c in history if c.stable_ref == "FIT-1")
    # Exact amount survives as TEXT, including the trailing zero.
    assert coffee.fingerprint == first_rows[0].fingerprint
    with engine.connect() as connection:
        assert (
            connection.scalar(
                text(
                    "SELECT amount FROM canonical_transaction WHERE canonical_id = :c"
                ),
                {"c": coffee.canonical_id},
            )
            == "-5.10"
        )

    second_rows = [
        # Same FITID and content: MATCH by stable ref.
        obs("x", fp(account_id, 2, "-5.10", "coffee"), "FIT-1"),
        # Same FITID, different amount: REVIEW (conflicting ref).
        obs("y", fp(account_id, 3, "101", "salary"), "FIT-2"),
        # Unknown: NEW.
        obs("z", fp(account_id, 4, "-20", "groceries"), "FIT-3"),
    ]
    second, plan = import_and_apply(engine, account_id, SHA_B, second_rows)
    assert [(d.outcome, d.reason) for d in plan.decisions] == [
        (Outcome.MATCH, Reason.STABLE_REF),
        (Outcome.REVIEW, Reason.CONFLICTING_REF),
        (Outcome.NEW, Reason.NO_CANDIDATE),
    ]
    assert second.outcome == ImportOutcome.PARTIAL
    assert second.canonical_ids["x"] == coffee.canonical_id
    assert "y" not in second.canonical_ids
    assert len(second.created) == 1
    assert prov.get_import(engine, second.import_id).outcome == "partial"

    stored = prov.observations_for_import(engine, second.import_id)
    assert [(o.row_index, o.row_key, o.outcome, o.reason) for o in stored] == [
        (0, "x", "match", "stable_ref"),
        (1, "y", "review", "conflicting_ref"),
        (2, "z", "new", "no_candidate"),
    ]
    assert stored[0].canonical_id == coffee.canonical_id
    assert stored[1].canonical_id is None
    salary = next(c for c in history if c.stable_ref == "FIT-2")
    assert stored[1].candidate_ids == [salary.canonical_id]
    assert stored[2].canonical_id == second.created[0]
    assert stored[1].amount == "101"
    assert stored[0].posted_on == date(2024, 1, 2)
    assert len(prov.canonical_history(engine, account_id)) == 3
    assert table_count(engine, "import_observation") == 5


def test_apply_plan_matches_occurrences_within_complete_coverage(engine):
    account_id = make_account(engine)
    rows = [obs(f"r{i}", fp(account_id, 5, "-3", "parking")) for i in range(2)]
    coverage = {
        "currency": "USD",
        "coverage_start": date(2024, 1, 1),
        "coverage_end": date(2024, 1, 31),
        "coverage_complete": True,
    }
    first, _ = import_and_apply(engine, account_id, SHA_A, rows, **coverage)
    assert len(first.created) == 2
    second, plan = import_and_apply(engine, account_id, SHA_B, rows, **coverage)
    assert [d.reason for d in plan.decisions] == [Reason.OCCURRENCE] * 2
    assert set(second.canonical_ids.values()) == set(first.created)
    assert second.created == ()


def test_apply_plan_is_atomic(engine, monkeypatch):
    account_id = make_account(engine)
    rows = [
        obs("a", fp(account_id, 2, "-1", "one")),
        obs("b", fp(account_id, 3, "-2", "two")),
    ]
    imported, _ = record(engine, account_id)
    plan = plan_reconciliation(rows, ())

    calls = []

    def crash():
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("simulated crash")
        return uuid.UUID(int=len(calls), version=4)

    # Scope the patch: monkeypatch.undo() would also revert fixture patches
    # (such as DATA_PATH) that teardown still relies on.
    with monkeypatch.context() as patch:
        patch.setattr(prov.uuid, "uuid4", crash)
        with pytest.raises(RuntimeError):
            apply(engine, imported.id, rows, plan)

    assert prov.get_import(engine, imported.id).outcome == ImportOutcome.PENDING
    assert table_count(engine, "import_observation") == 0
    assert table_count(engine, "canonical_transaction") == 0
    # Recoverable: the same import applies cleanly afterwards.
    assert len(apply(engine, imported.id, rows, plan).created) == 2


def test_apply_plan_validates_plan_and_scope(engine):
    account_id = make_account(engine, "1")
    other_id = make_account(engine, "2")
    other_result, _ = import_and_apply(
        engine, other_id, SHA_A, [obs("o", fp(other_id, 2, "-1", "other"))]
    )
    foreign = other_result.created[0]
    rows = [obs("a", fp(account_id, 2, "-1", "other"))]
    imported, _ = record(engine, account_id)

    bad_plans = [
        Plan((), ()),
        Plan((Decision("zzz", Outcome.NEW, Reason.NO_CANDIDATE),), ()),
        Plan((Decision("a", Outcome.MATCH, Reason.STABLE_REF),), ()),
        Plan((Decision("a", Outcome.NEW, Reason.NO_CANDIDATE, (foreign,)),), ()),
        # A canonical of another account is never linked.
        Plan((Decision("a", Outcome.MATCH, Reason.STABLE_REF, (foreign,)),), ()),
        Plan(
            (Decision("a", Outcome.MATCH, Reason.STABLE_REF, (str(uuid.uuid4()),)),),
            (),
        ),
    ]
    for plan in bad_plans:
        with pytest.raises(prov.ProvenanceError):
            apply(engine, imported.id, rows, plan)

    wrong_account = [obs("a", fp(other_id, 2, "-1", "other"))]
    with pytest.raises(prov.ProvenanceError):
        apply(
            engine, imported.id, wrong_account, plan_reconciliation(wrong_account, ())
        )
    assert prov.get_import(engine, imported.id).outcome == ImportOutcome.PENDING
    assert table_count(engine, "import_observation") == 1


# ------------------------------------------------------------- stale plans

JANUARY = {
    "currency": "USD",
    "coverage_start": date(2024, 1, 1),
    "coverage_end": date(2024, 1, 31),
}


def snapshot(engine):
    tables = ("statement_import", "import_observation", "canonical_transaction")
    with engine.connect() as connection:
        return {
            table: connection.execute(text(f"SELECT * FROM {table}")).all()
            for table in tables
        }


def test_stale_plan_after_coverage_revoked_changes_nothing(engine):
    account_id = make_account(engine)
    row = obs("r1", fp(account_id, 5, "-3", "parking"))
    first, _ = import_and_apply(
        engine, account_id, SHA_A, [row], coverage_complete=True, **JANUARY
    )
    (canonical_id,) = first.created

    imported, created = record(
        engine, account_id, SHA_B, coverage_complete=True, **JANUARY
    )
    assert created and imported.evidence_generation == 1
    inputs = prov.planning_inputs(engine, imported.id)
    stale = plan_reconciliation([row], inputs.history, inputs.coverage)
    assert stale.decisions[0].outcome == Outcome.MATCH

    # Same metadata again: no new evidence, so the generation is unchanged.
    again, _ = record(engine, account_id, SHA_B, coverage_complete=True, **JANUARY)
    assert again.evidence_generation == 1
    # Coverage revoked for the same bytes and account: same import, new evidence.
    revoked, created = record(engine, account_id, SHA_B, **JANUARY)
    assert not created
    assert revoked.id == imported.id
    assert revoked.evidence_generation == 2
    assert not revoked.coverage_complete

    before = snapshot(engine)
    with pytest.raises(prov.StalePlanError):
        prov.apply_plan(
            engine,
            imported.id,
            [row],
            stale,
            evidence_generation=inputs.evidence_generation,
            history_count=inputs.history_count,
        )
    assert snapshot(engine) == before
    assert prov.get_import(engine, imported.id).outcome == ImportOutcome.PENDING

    fresh_inputs = prov.planning_inputs(engine, imported.id)
    assert fresh_inputs.evidence_generation == 2
    assert fresh_inputs.coverage == ()
    fresh = plan_reconciliation([row], fresh_inputs.history, fresh_inputs.coverage)
    assert [(d.outcome, d.reason) for d in fresh.decisions] == [
        (Outcome.REVIEW, Reason.UNCERTAIN_COVERAGE)
    ]
    result = prov.apply_plan(
        engine,
        imported.id,
        [row],
        fresh,
        evidence_generation=fresh_inputs.evidence_generation,
        history_count=fresh_inputs.history_count,
    )
    assert result.outcome == ImportOutcome.PARTIAL
    (stored,) = prov.observations_for_import(engine, imported.id)
    assert stored.outcome == "review"
    assert stored.canonical_id is None
    assert stored.candidate_ids == [canonical_id]


def test_stale_plan_after_history_changes_nothing(engine):
    account_id = make_account(engine)
    rows = [obs("r1", fp(account_id, 5, "-3", "parking"))]
    first, _ = record(engine, account_id, SHA_A)
    second, _ = record(engine, account_id, SHA_B)
    first_inputs = prov.planning_inputs(engine, first.id)
    second_inputs = prov.planning_inputs(engine, second.id)
    stale = plan_reconciliation(rows, second_inputs.history, second_inputs.coverage)
    assert stale.decisions[0].outcome == Outcome.NEW

    # Another import of the same account is applied in between.
    prov.apply_plan(
        engine,
        first.id,
        rows,
        plan_reconciliation(rows, first_inputs.history),
        evidence_generation=first_inputs.evidence_generation,
        history_count=first_inputs.history_count,
    )
    before = snapshot(engine)
    with pytest.raises(prov.StalePlanError):
        prov.apply_plan(
            engine,
            second.id,
            rows,
            stale,
            evidence_generation=second_inputs.evidence_generation,
            history_count=second_inputs.history_count,
        )
    assert snapshot(engine) == before
    assert table_count(engine, "canonical_transaction") == 1

    fresh_inputs = prov.planning_inputs(engine, second.id)
    fresh = plan_reconciliation(rows, fresh_inputs.history, fresh_inputs.coverage)
    assert fresh.decisions[0].outcome == Outcome.REVIEW
    result = prov.apply_plan(
        engine,
        second.id,
        rows,
        fresh,
        evidence_generation=fresh_inputs.evidence_generation,
        history_count=fresh_inputs.history_count,
    )
    assert result.created == ()
    assert table_count(engine, "canonical_transaction") == 1


# ------------------------------------------------------------- scope checks


def _assert_out_of_scope(engine, import_id, rows, plan):
    before = snapshot(engine)
    with pytest.raises(prov.OutOfScopeError):
        apply(engine, import_id, rows, plan)
    assert snapshot(engine) == before
    assert prov.get_import(engine, import_id).outcome == ImportOutcome.PENDING


def test_review_candidate_of_another_account_is_rejected(engine):
    account_id = make_account(engine, "1")
    other_id = make_account(engine, "2")
    other, _ = import_and_apply(
        engine, other_id, SHA_A, [obs("o", fp(other_id, 2, "-1", "one"))]
    )
    rows = [obs("a", fp(account_id, 2, "-1", "one"))]
    imported, _ = record(engine, account_id, SHA_A)
    review = Plan((Decision("a", Outcome.REVIEW, Reason.NEAR_DATE, other.created),), ())
    _assert_out_of_scope(engine, imported.id, rows, review)


def test_candidates_in_another_currency_are_rejected(engine):
    account_id = make_account(engine)
    euro, _ = import_and_apply(
        engine,
        account_id,
        SHA_A,
        [obs("e", fp(account_id, 2, "-1", "one", currency="EUR"), "FIT-E")],
        currency="EUR",
    )
    (euro_id,) = euro.created
    rows = [obs("a", fp(account_id, 2, "-1", "one"), "FIT-E")]
    imported, _ = record(engine, account_id, SHA_B, currency="USD")

    match = Plan((Decision("a", Outcome.MATCH, Reason.STABLE_REF, (euro_id,)),), ())
    _assert_out_of_scope(engine, imported.id, rows, match)
    review = Plan(
        (Decision("a", Outcome.REVIEW, Reason.CONFLICTING_REF, (euro_id,)),), ()
    )
    _assert_out_of_scope(engine, imported.id, rows, review)
    # An observation in another currency than the statement's is refused too.
    euro_rows = [obs("a", fp(account_id, 2, "-1", "one", currency="EUR"))]
    _assert_out_of_scope(
        engine, imported.id, euro_rows, plan_reconciliation(euro_rows, ())
    )

    # planning_inputs scopes history to the statement's currency: the EUR
    # canonical is not a candidate and the USD row is new.
    inputs = prov.planning_inputs(engine, imported.id)
    assert inputs.history == ()
    plan = plan_reconciliation(rows, inputs.history, inputs.coverage)
    assert plan.decisions[0].outcome == Outcome.NEW
    assert apply(engine, imported.id, rows, plan).outcome == ImportOutcome.SUCCEEDED


def test_reused_ref_across_currencies_without_declared_currency(engine):
    """#74: an import with no declared currency sees the whole account's
    history. The planner scopes stable refs by currency, so a USD row reusing
    an EUR canonical's FITID is NEW, not a cross-currency candidate."""
    account_id = make_account(engine)
    euro, _ = import_and_apply(
        engine,
        account_id,
        SHA_A,
        [obs("e", fp(account_id, 2, "-5", "eur", currency="EUR"), "FIT-E")],
        currency="EUR",
    )
    (euro_id,) = euro.created

    rows = [
        obs("u", fp(account_id, 3, "-7", "usd"), "FIT-E"),
        obs("e2", fp(account_id, 2, "-5", "eur", currency="EUR"), "FIT-E"),
    ]
    imported, _ = record(engine, account_id, SHA_B)  # no declared currency
    inputs = prov.planning_inputs(engine, imported.id)
    assert [c.canonical_id for c in inputs.history] == [euro_id]
    plan = plan_reconciliation(rows, inputs.history, inputs.coverage)
    assert [(d.outcome, d.canonical_ids) for d in plan.decisions] == [
        (Outcome.NEW, ()),
        (Outcome.MATCH, (euro_id,)),
    ]
    result = apply(engine, imported.id, rows, plan)
    assert result.outcome == ImportOutcome.SUCCEEDED
    assert table_count(engine, "canonical_transaction") == 2


# ------------------------------------------------ SQLite refresh races (#73)


@pytest.fixture
def sqlite_pair(sqlite_url):
    """Two independent engines (separate connection pools) on one SQLite file."""
    db.init_db()
    first = db.get_engine()
    # Same configuration and pragmas as core.db, but not the cached engine.
    second = db._engine_for.__wrapped__(first.url)
    assert first is not second
    assert first.url.database == second.url.database
    yield first, second
    second.dispose()
    first.dispose()


def interleave(monkeypatch, competitor):
    """Run ``competitor`` once, between record_import's read and its write."""
    original = prov._refresh_values
    calls = []

    def hooked(existing, fields):
        calls.append(existing.evidence_generation)
        if len(calls) == 1:
            competitor()
        return original(existing, fields)

    monkeypatch.setattr(prov, "_refresh_values", hooked)
    return calls


def test_concurrent_refreshes_never_share_a_generation(sqlite_pair, monkeypatch):
    a, b = sqlite_pair
    account_id = make_account(a)
    imported, _ = record(a, account_id)
    assert imported.evidence_generation == 1
    seen = {}

    def refresh_on_b():
        row, created = record(b, account_id, coverage_complete=True, **JANUARY)
        seen["b"] = row

    calls = interleave(monkeypatch, refresh_on_b)
    mine, created = record(
        a,
        account_id,
        currency="USD",
        coverage_start=date(2024, 1, 1),
        coverage_end=date(2024, 1, 15),
    )
    # A read generation 1; B (also through the hook) read 1 and committed 2;
    # A lost its compare-and-set, re-read 2 and recomputed from B's state.
    assert calls == [1, 1, 2]
    assert not created
    assert seen["b"].evidence_generation == 2
    assert seen["b"].coverage_complete
    assert mine.id == imported.id
    assert mine.evidence_generation == 3
    assert (mine.coverage_end, mine.coverage_complete) == (date(2024, 1, 15), False)
    assert mine.attempt_count == 3
    stored = prov.get_import(b, imported.id)
    assert (stored.evidence_generation, stored.coverage_end) == (3, date(2024, 1, 15))

    # A plan made from B's evidence (generation 2) is stale.
    rows = [obs("r1", fp(account_id, 5, "-3", "parking"))]
    with pytest.raises(prov.StalePlanError):
        prov.apply_plan(
            a,
            imported.id,
            rows,
            plan_reconciliation(rows, ()),
            evidence_generation=2,
            history_count=0,
        )


@pytest.mark.parametrize("same_metadata", [True, False])
def test_refresh_cannot_reopen_an_import_completed_concurrently(
    sqlite_pair, monkeypatch, same_metadata
):
    a, b = sqlite_pair
    account_id = make_account(a)
    imported, _ = record(a, account_id, **JANUARY)
    rows = [obs("r1", fp(account_id, 5, "-3", "parking"))]

    def apply_on_b():
        inputs = prov.planning_inputs(b, imported.id)
        prov.apply_plan(
            b,
            imported.id,
            rows,
            plan_reconciliation(rows, inputs.history, inputs.coverage),
            evidence_generation=inputs.evidence_generation,
            history_count=inputs.history_count,
        )

    calls = interleave(monkeypatch, apply_on_b)
    if same_metadata:
        # The refresh read "pending" but must not write "pending" back.
        row, created = record(a, account_id, **JANUARY)
        assert not created
        assert row.outcome == ImportOutcome.SUCCEEDED
    else:
        with pytest.raises(prov.ImportConflictError):
            record(a, account_id, currency="USD")
    assert len(calls) == 2

    stored = prov.get_import(b, imported.id)
    assert stored.outcome == ImportOutcome.SUCCEEDED
    assert stored.evidence_generation == 1
    assert stored.completed_at is not None
    assert (stored.currency, stored.coverage_end) == ("USD", date(2024, 1, 31))
    assert table_count(b, "import_observation") == 1
    assert table_count(b, "canonical_transaction") == 1


def test_fail_import_follows_the_same_compare_and_set_rule(sqlite_pair, monkeypatch):
    a, b = sqlite_pair
    account_id = make_account(a)
    imported, _ = record(a, account_id)

    # A refresh that read "pending" while B marked the import failed acts on
    # the failed state it re-reads (reopening is legal from failed) instead
    # of writing over a state it never saw.
    with monkeypatch.context() as patch:
        calls = interleave(
            patch, lambda: prov.fail_import(b, imported.id, "parse_error")
        )
        row, _ = record(a, account_id, profile_name="bank-x", profile_version=2)
    assert len(calls) == 2
    assert row.outcome == ImportOutcome.PENDING
    assert row.error_code is None
    assert row.evidence_generation == 2

    # A failure found under old evidence cannot fail the refreshed import.
    with pytest.raises(prov.ProvenanceError):
        prov.fail_import(b, imported.id, "parse_error", evidence_generation=1)
    assert prov.get_import(b, imported.id).outcome == ImportOutcome.PENDING
    prov.fail_import(b, imported.id, "parse_error", evidence_generation=2)
    assert prov.get_import(a, imported.id).outcome == ImportOutcome.FAILED

    # A completed import is never failed.
    reopened, _ = record(a, account_id, profile_name="bank-x", profile_version=2)
    inputs = prov.planning_inputs(a, reopened.id)
    rows = [obs("r1", fp(account_id, 5, "-3", "parking"))]
    prov.apply_plan(
        a,
        reopened.id,
        rows,
        plan_reconciliation(rows, inputs.history),
        evidence_generation=inputs.evidence_generation,
        history_count=inputs.history_count,
    )
    before = snapshot(b)
    with pytest.raises(prov.ProvenanceError):
        prov.fail_import(b, reopened.id, "internal_error")
    assert snapshot(b) == before


# -------------------------------------------------------------- uniqueness


def test_one_observation_per_canonical_per_import(engine):
    account_id = make_account(engine)
    first, _ = import_and_apply(
        engine, account_id, SHA_A, [obs("a", fp(account_id, 2, "-1", "one"))]
    )
    canonical_id = first.created[0]

    rows = [
        obs("x", fp(account_id, 2, "-1", "one")),
        obs("y", fp(account_id, 2, "-1", "one")),
    ]
    double_link = Plan(
        tuple(
            Decision(row.row_id, Outcome.MATCH, Reason.OCCURRENCE, (canonical_id,))
            for row in rows
        ),
        (),
    )
    imported, _ = record(engine, account_id, SHA_B)
    with pytest.raises(prov.ProvenanceError):
        apply(engine, imported.id, rows, double_link)
    assert prov.get_import(engine, imported.id).outcome == ImportOutcome.PENDING
    assert table_count(engine, "import_observation") == 1

    # The database enforces it too; rows in review (NULL) never conflict.
    insert = text(
        "INSERT INTO import_observation (import_id, row_index, row_key, posted_on, "
        "amount, currency, description_key, outcome, reason, canonical_id, "
        "created_at) VALUES (:i, :n, :k, '2024-01-02', '-1', 'USD', 'one', "
        ":outcome, 'occurrence', :c, '2024-01-02 00:00:00')"
    )
    with engine.begin() as connection:
        for n in (0, 1):
            connection.execute(
                insert,
                {
                    "i": imported.id,
                    "n": n,
                    "k": f"r{n}",
                    "outcome": "review",
                    "c": None,
                },
            )
        connection.execute(
            insert,
            {
                "i": imported.id,
                "n": 2,
                "k": "r2",
                "outcome": "match",
                "c": canonical_id,
            },
        )
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(
            insert,
            {
                "i": imported.id,
                "n": 3,
                "k": "r3",
                "outcome": "match",
                "c": canonical_id,
            },
        )
    # A linked review row is refused by the check constraint.
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(
            insert,
            {
                "i": first.import_id,
                "n": 9,
                "k": "r9",
                "outcome": "review",
                "c": canonical_id,
            },
        )


# ---------------------------------------------------------------- delivery


def _canonical(engine):
    account_id = make_account(engine)
    result, _ = import_and_apply(
        engine, account_id, SHA_A, [obs("a", fp(account_id, 2, "-1", "one"))]
    )
    return result.created[0]


def test_delivery_state_machine(engine):
    canonical_id = _canonical(engine)
    delivery = prov.begin_delivery(engine, canonical_id, "sure-acct")
    assert delivery.state == DeliveryState.PENDING
    assert delivery.attempts == 1
    assert delivery.external_id == canonical_id
    assert delivery.remote_id is None

    # Only one in-flight attempt, and never a second Sure account.
    with pytest.raises(prov.IllegalDeliveryTransition):
        prov.begin_delivery(engine, canonical_id, "sure-acct")
    with pytest.raises(prov.IllegalDeliveryTransition):
        prov.begin_delivery(engine, canonical_id, "sure-other")
    # Compare-and-set on the attempt number.
    with pytest.raises(prov.IllegalDeliveryTransition):
        prov.mark_delivered(engine, delivery.id, attempt=2, remote_id="r-1")
    # Fixed codes only.
    with pytest.raises(prov.ProvenanceError):
        prov.mark_failed(engine, delivery.id, attempt=1, code="HTTP 500 for payee X")

    failed = prov.mark_failed(engine, delivery.id, attempt=1, code="http_server_error")
    assert failed.state == DeliveryState.FAILED
    assert failed.last_error_code == DeliveryErrorCode.HTTP_SERVER_ERROR
    with pytest.raises(prov.IllegalDeliveryTransition):
        prov.mark_ambiguous(engine, delivery.id, attempt=1)

    retry = prov.begin_delivery(engine, canonical_id, "sure-acct")
    assert (retry.id, retry.state, retry.attempts) == (delivery.id, "pending", 2)
    # A stale worker still holding attempt 1 cannot finish attempt 2.
    with pytest.raises(prov.IllegalDeliveryTransition):
        prov.mark_delivered(engine, delivery.id, attempt=1, remote_id="r-1")

    ambiguous = prov.mark_ambiguous(engine, delivery.id, attempt=2)
    assert ambiguous.state == DeliveryState.AMBIGUOUS
    with pytest.raises(prov.IllegalDeliveryTransition):
        prov.begin_delivery(engine, canonical_id, "sure-acct")
    with pytest.raises(prov.IllegalDeliveryTransition):
        prov.mark_ambiguous(engine, delivery.id, attempt=2)

    done = prov.mark_delivered(engine, delivery.id, attempt=2, remote_id="remote-1")
    assert done.state == DeliveryState.SUCCEEDED
    assert done.remote_id == "remote-1"
    assert done.last_error_code is None
    assert done.delivered_at is not None and done.delivered_at.tzinfo is None

    # Succeeded is terminal.
    for action in (
        lambda: prov.begin_delivery(engine, canonical_id, "sure-acct"),
        lambda: prov.mark_failed(
            engine, delivery.id, attempt=2, code="connection_error"
        ),
        lambda: prov.mark_ambiguous(engine, delivery.id, attempt=2),
        lambda: prov.mark_delivered(engine, delivery.id, attempt=2, remote_id="r-2"),
    ):
        with pytest.raises(prov.IllegalDeliveryTransition):
            action()
    assert prov.get_delivery(engine, canonical_id).remote_id == "remote-1"
    assert table_count(engine, "delivery") == 1


def test_delivery_rejects_unknown_or_malformed_canonical(engine):
    with pytest.raises(prov.ProvenanceError):
        prov.begin_delivery(engine, "not-a-uuid", "sure-acct")
    with pytest.raises(prov.ProvenanceError):
        prov.begin_delivery(engine, str(uuid.uuid4()), "sure-acct")
    with pytest.raises(prov.IllegalDeliveryTransition):
        prov.mark_ambiguous(engine, 12345, attempt=1)
    assert table_count(engine, "delivery") == 0


def test_crash_after_begin_delivery_leaves_recoverable_pending_row(engine):
    canonical_id = _canonical(engine)
    prov.begin_delivery(engine, canonical_id, "sure-acct")
    # Simulated crash: the process dies before the network call returns and
    # all of its connections are gone.
    engine.dispose()
    db._engine_for.cache_clear()
    restarted = db.get_engine()

    pending = prov.deliveries_in_state(restarted, "pending")
    assert [(d.canonical_id, d.attempts) for d in pending] == [(canonical_id, 1)]
    assert pending[0].external_id == canonical_id

    # Recovery: the request may have reached Sure, so it becomes ambiguous and
    # is resolved by an external_id lookup, never by blindly re-posting.
    recovered = prov.mark_ambiguous(restarted, pending[0].id, attempt=1)
    assert recovered.state == DeliveryState.AMBIGUOUS
    assert prov.deliveries_in_state(restarted, "pending") == []
    absent = prov.mark_failed(
        restarted, recovered.id, attempt=1, code="remote_not_found"
    )
    assert absent.state == DeliveryState.FAILED
    assert prov.begin_delivery(restarted, canonical_id, "sure-acct").attempts == 2
    restarted.dispose()


# ------------------------------------------------------------------ privacy


def test_no_filenames_or_paths_are_stored(engine, tmp_path):
    account_id = make_account(engine)
    statement = tmp_path / "SECRET-NAME-checking-2024.ofx"
    statement.write_bytes(b"synthetic statement bytes")
    sha = prov.sha256_file(statement)
    assert sha == prov.sha256_bytes(b"synthetic statement bytes")

    rows = [obs("r1", fp(account_id, 2, "-1", "one"), "F1")]
    imported, _ = record(engine, account_id, sha)
    plan = plan_reconciliation(rows, ())
    apply(
        engine,
        imported.id,
        rows,
        plan,
        source_metadata={
            "r1": {
                "source_name": statement.name,
                "path": str(statement),
                "raw_payee": "SYNTHETIC PAYEE",
                "account_id": "000123456789",
                "ledger_balance": Decimal("10.00"),
                "statement_number": 1,
                "row_number": 1,
                "fitid_status": "unique",
                "user_on": date(2024, 1, 1),
            }
        },
    )
    stored = prov.observations_for_import(engine, imported.id)[0]
    assert stored.source_metadata == {
        "fitid_status": "unique",
        "row_number": 1,
        "statement_number": 1,
        "user_on": "2024-01-01",
    }

    with engine.connect() as connection:
        dump = repr(
            [
                connection.execute(text(f"SELECT * FROM {table}")).all()
                for table in sorted(NEW_TABLES)
            ]
        )
    for forbidden in (
        statement.name,
        "SECRET-NAME",
        str(tmp_path),
        "SYNTHETIC PAYEE",
        "000123456789",
    ):
        assert forbidden not in dump
    assert sha in dump

    with pytest.raises(prov.ProvenanceError):
        apply(
            engine,
            record(engine, account_id, SHA_B)[0].id,
            rows,
            plan,
            source_metadata={"r1": {"fitid_status": "made-up"}},
        )


def local_evidence(account_id, digest=SHA_A, *, complete=True):
    return local.ImportEvidence(
        account_id=account_id,
        file_sha256=digest,
        source_format="csv",
        profile_name="bank-x",
        profile_version=1,
        currency="USD",
        coverage_start=date(2024, 1, 1),
        coverage_end=date(2024, 1, 31),
        coverage_complete=complete,
    )


def test_shared_local_reconciliation_preserves_occurrences_and_replays(engine):
    account_id = make_account(engine)
    fingerprint = fp(account_id, 5, "-3", "parking")
    evidence = local_evidence(account_id)
    counts = []
    for digest, size in ((SHA_A, 2), (SHA_B, 2), ("c" * 64, 3)):
        rows = [obs(str(i), fingerprint) for i in range(size)]
        submitted = replace(evidence, file_sha256=digest)
        result = local.reconcile_local_import(engine, submitted, rows)
        assert result.outcome == ImportOutcome.SUCCEEDED
        assert not result.replayed
        assert result.unconfirmed_canonical_ids == ()
        counts.append(len(result.created_canonical_ids))
        assert len({row.canonical_id for row in result.rows}) == size

        replay = local.reconcile_local_import(engine, submitted, rows)
        assert replay.import_id == result.import_id
        assert replay.replayed
        assert replay.rows == result.rows
        assert replay.created_canonical_ids == ()
        assert replay.unconfirmed_canonical_ids is None
    assert counts == [2, 0, 1]
    assert table_count(engine, "canonical_transaction") == 3
    assert table_count(engine, "statement_import") == 3
    assert table_count(engine, "import_observation") == 7
    assert table_count(engine, "delivery") == 0


def test_shared_local_reconciliation_surfaces_reviews_and_unconfirmed(engine):
    account_id = make_account(engine)
    evidence = local_evidence(account_id)
    old = [obs("a", fp(account_id, 5, "-3", "parking"))]
    first = local.reconcile_local_import(engine, evidence, old)
    (canonical_id,) = first.created_canonical_ids

    result = local.reconcile_local_import(
        engine, replace(evidence, file_sha256=SHA_B), []
    )
    assert result.unconfirmed_canonical_ids == (canonical_id,)

    incomplete = replace(evidence, file_sha256="c" * 64, coverage_complete=False)
    review = local.reconcile_local_import(engine, incomplete, old)
    (row,) = review.rows
    assert review.outcome == ImportOutcome.PARTIAL
    assert review.created_canonical_ids == ()
    assert row.outcome == Outcome.REVIEW
    assert row.reason == Reason.UNCERTAIN_COVERAGE
    assert row.canonical_id is None
    assert row.candidate_ids == (canonical_id,)
    assert local.reconcile_local_import(engine, incomplete, old).rows == review.rows
    assert table_count(engine, "canonical_transaction") == 1
    assert table_count(engine, "delivery") == 0


def test_shared_local_reconciliation_rejects_replay_with_changed_inputs(engine):
    account_id = make_account(engine)
    other_account = make_account(engine, "other")
    evidence = local_evidence(account_id)
    rows = [obs("a", fp(account_id, 5, "-3", "parking"))]
    first = local.reconcile_local_import(engine, evidence, rows)
    with pytest.raises(prov.OutOfScopeError):
        local.reconcile_local_import(
            engine, replace(evidence, account_id=other_account), rows
        )
    with pytest.raises(prov.ImportConflictError):
        local.reconcile_local_import(engine, replace(evidence, profile_version=2), rows)
    with pytest.raises(prov.ImportConflictError):
        local.reconcile_local_import(
            engine, evidence, [obs("a", fp(account_id, 5, "-4", "parking"))]
        )
    equivalent = [obs("a", fp(account_id, 5, "-3.00", "parking"))]
    replay = local.reconcile_local_import(engine, evidence, equivalent)
    assert replay.rows == first.rows
    assert table_count(engine, "statement_import") == 1
    assert table_count(engine, "canonical_transaction") == 1


def test_shared_local_reconciliation_cannot_adopt_new_evidence(engine, monkeypatch):
    account_id = make_account(engine)
    evidence = local_evidence(account_id)
    rows = [obs("a", fp(account_id, 5, "-3", "parking"))]
    inputs_original = prov.planning_inputs

    def inputs_after_refresh(engine, import_id):
        record(
            engine,
            account_id,
            source_format="csv",
            currency="USD",
            profile_name="bank-x",
            profile_version=2,
        )
        return inputs_original(engine, import_id)

    monkeypatch.setattr(prov, "planning_inputs", inputs_after_refresh)
    with pytest.raises(prov.StalePlanError):
        local.reconcile_local_import(engine, evidence, rows)
    assert table_count(engine, "canonical_transaction") == 0
    assert table_count(engine, "import_observation") == 0
    assert table_count(engine, "statement_import") == 1


def test_shared_local_reconciliation_requires_currency_for_complete_coverage(engine):
    account_id = make_account(engine)
    evidence = replace(local_evidence(account_id), currency=None)
    rows = [obs("a", fp(account_id, 5, "-3", "parking"))]
    with pytest.raises(prov.ProvenanceError, match="requires a statement currency"):
        local.reconcile_local_import(engine, evidence, rows)
    assert table_count(engine, "statement_import") == 0


def test_shared_local_reconciliation_cannot_commit_against_stale_history(
    engine, monkeypatch
):
    account_id = make_account(engine)
    evidence = local_evidence(account_id)
    rows = [obs("a", fp(account_id, 5, "-3", "parking"))]
    original = local.plan_reconciliation

    def plan_then_competitor(observations, history, coverage):
        stale_plan = original(observations, history, coverage)
        import_and_apply(engine, account_id, SHA_B, rows, **JANUARY)
        return stale_plan

    monkeypatch.setattr(local, "plan_reconciliation", plan_then_competitor)
    with pytest.raises(prov.StalePlanError):
        local.reconcile_local_import(engine, evidence, rows)
    assert table_count(engine, "canonical_transaction") == 1
    assert table_count(engine, "import_observation") == 1
    statement, _ = record(
        engine,
        account_id,
        source_format="csv",
        currency="USD",
        profile_name="bank-x",
        profile_version=1,
        coverage_start=evidence.coverage_start,
        coverage_end=evidence.coverage_end,
        coverage_complete=True,
    )
    assert statement.outcome == ImportOutcome.PENDING
    assert prov.observations_for_import(engine, statement.id) == []


@pytest.mark.parametrize("winner", ["same_evidence", "changed_coverage", "failed"])
def test_concurrent_duplicate_import_replay_requires_same_evidence_and_completion(
    engine, monkeypatch, winner
):
    account_id = make_account(engine)
    evidence = local_evidence(account_id)
    rows = [obs("a", fp(account_id, 5, "-3", "parking"))]
    imported, _ = record(
        engine,
        account_id,
        source_format="csv",
        profile_name="bank-x",
        profile_version=1,
        currency="USD",
        coverage_start=evidence.coverage_start,
        coverage_end=evidence.coverage_end,
        coverage_complete=True,
    )
    original = local.plan_reconciliation
    winner_canonical_id = None

    def plan_then_competitor(observations, history, coverage):
        nonlocal winner_canonical_id
        plan = original(observations, history, coverage)
        if winner == "failed":
            prov.fail_import(engine, imported.id, "parse_error")
            return plan
        if winner == "changed_coverage":
            record(
                engine,
                account_id,
                source_format="csv",
                profile_name="bank-x",
                profile_version=1,
                currency="USD",
                coverage_start=evidence.coverage_start,
                coverage_end=evidence.coverage_end,
                coverage_complete=False,
            )
        inputs = prov.planning_inputs(engine, imported.id)
        applied = prov.apply_plan(
            engine,
            imported.id,
            rows,
            original(rows, inputs.history, inputs.coverage),
            evidence_generation=inputs.evidence_generation,
            history_count=inputs.history_count,
        )
        winner_canonical_id = applied.canonical_ids["a"]
        return plan

    monkeypatch.setattr(local, "plan_reconciliation", plan_then_competitor)
    if winner == "failed":
        with pytest.raises(prov.ProvenanceError) as caught:
            local.reconcile_local_import(engine, evidence, rows)
        assert type(caught.value) is prov.ProvenanceError
        assert prov.get_import(engine, imported.id).outcome == ImportOutcome.FAILED
    elif winner == "changed_coverage":
        with pytest.raises(prov.StalePlanError, match="evidence changed"):
            local.reconcile_local_import(engine, evidence, rows)
        current = prov.get_import(engine, imported.id)
        assert current.outcome == ImportOutcome.SUCCEEDED
        assert not current.coverage_complete
    else:
        result = local.reconcile_local_import(engine, evidence, rows)
        assert result.replayed
        assert result.outcome == ImportOutcome.SUCCEEDED
        assert len(result.rows) == 1
        assert result.rows[0].row_id == "a"
        assert result.rows[0].outcome == Outcome.NEW
        assert result.rows[0].canonical_id == winner_canonical_id
        assert result.created_canonical_ids == ()

    assert table_count(engine, "canonical_transaction") == int(winner != "failed")
    assert table_count(engine, "import_observation") == int(winner != "failed")
    assert table_count(engine, "statement_import") == 1


def test_apply_plan_raises_typed_error_when_completed_concurrently(
    sqlite_pair,
):
    """#85: apply_plan raises ImportCompletedConcurrentlyError, a typed conflict,
    when another caller completes the import between planning and applying."""
    a, b = sqlite_pair
    account_id = make_account(a)
    evidence = local_evidence(account_id)
    rows = [obs("a", fp(account_id, 5, "-3", "parking"))]
    imported, _ = record(
        a,
        account_id,
        source_format="csv",
        profile_name="bank-x",
        profile_version=1,
        currency="USD",
        coverage_start=evidence.coverage_start,
        coverage_end=evidence.coverage_end,
        coverage_complete=True,
    )

    inputs = prov.planning_inputs(a, imported.id)
    plan = plan_reconciliation(rows, inputs.history, inputs.coverage)

    # A second caller applies the import on a separate connection.
    competitor_inputs = prov.planning_inputs(b, imported.id)
    prov.apply_plan(
        b,
        imported.id,
        rows,
        plan_reconciliation(
            rows, competitor_inputs.history, competitor_inputs.coverage
        ),
        evidence_generation=competitor_inputs.evidence_generation,
        history_count=competitor_inputs.history_count,
    )

    with pytest.raises(prov.ImportCompletedConcurrentlyError):
        prov.apply_plan(
            a,
            imported.id,
            rows,
            plan,
            evidence_generation=inputs.evidence_generation,
            history_count=inputs.history_count,
        )
    # The typed error is a conflict, not a stale plan.
    assert issubclass(prov.ImportCompletedConcurrentlyError, prov.ImportConflictError)
    assert not issubclass(prov.ImportCompletedConcurrentlyError, prov.StalePlanError)
    assert prov.get_import(a, imported.id).outcome == ImportOutcome.SUCCEEDED
