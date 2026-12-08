"""Durable delivery of canonical transactions to Sure (#7).

Synthetic data only, no network: the real ``TransactionsClient`` talks to an
in-memory fake Sure. Service tests run on SQLite and, when
``SURE_SYNC_TEST_POSTGRES_URL`` is set, on PostgreSQL in a throwaway schema.
"""

import os
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
import requests
from sqlalchemy import create_engine, make_url, text
from sqlmodel import Session

from core import db
from core.clients.transactions_client import SURE_SOURCE, TransactionsClient
from core.helpers.clock import utc_now
from core.models.account import Account
from core.models.provenance import DeliveryErrorCode, DeliveryState
from core.models.transaction import Transaction
from core.services import delivery as dl
from core.services import provenance as prov
from core.services.reconciliation import (
    Fingerprint,
    Observation,
    plan_reconciliation,
)

SURE_ACCOUNT = "11111111-1111-4111-8111-111111111111"
OTHER_ACCOUNT = "22222222-2222-4222-8222-222222222222"
TEXT = dl.DeliveryText(name="Synthetic Payee")
NOW_RECOVER = {"stale_after": timedelta(0)}


# ------------------------------------------------------------------ engine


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
    # Throwaway schema, so the shared test database stays empty for the
    # migration tests that need it.
    schema = f"dlv_{uuid.uuid4().hex[:12]}"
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


def make_canonical(engine, amount="-12.34", day=2):
    account = Account(
        sure_account_id=SURE_ACCOUNT,
        bank_name="Example Bank",
        account_id=f"synthetic-{uuid.uuid4().hex[:8]}",
        account_name="Example Checking",
    )
    with Session(engine, expire_on_commit=False) as session:
        session.add(account)
        session.commit()
    imported, _ = prov.record_import(
        engine,
        account_id=account.id,
        file_sha256=uuid.uuid4().hex * 2,
        source_format="ofx",
    )
    rows = [
        Observation(
            row_id="r1",
            fingerprint=Fingerprint(
                account=prov.account_key(account.id),
                currency="USD",
                posted_on=date(2024, 1, day),
                amount=Decimal(amount),
                description_key="synthetic payee",
            ),
        )
    ]
    inputs = prov.planning_inputs(engine, imported.id)
    result = prov.apply_plan(
        engine,
        imported.id,
        rows,
        plan_reconciliation(rows, inputs.history, inputs.coverage),
        evidence_generation=inputs.evidence_generation,
        history_count=inputs.history_count,
    )
    return result.created[0]


# --------------------------------------------------------------- fake Sure


class FakeResponse:
    def __init__(self, status, body=None, headers=None):
        self.status_code = status
        self._body = body
        self.headers = {"Content-Type": "application/json", **(headers or {})}
        self.text = "" if body is None else str(body)

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class FakeSure:
    """Sure's keyed create and list endpoints, in memory.

    ``faults`` is a queue of POST behaviours: ``"timeout_after_write"``
    (Sure commits, the client times out), ``"timeout_after_unkeyed_write"``
    (Sure commits the entry *without* the key, the client times out),
    ``"500"``, ``"422"``, or ``"connect"`` (never reaches Sure). ``hide_on_list`` hides keyed entries
    from that many list calls (an entry moved outside the window).
    """

    def __init__(self, old_server=False, seed=True):
        self.old_server = old_server
        # list_old_shape: the list endpoint omits the contract's keys (while
        # the create response still echoes them).
        self.list_old_shape = False
        self.entries = []
        self.posts = []
        self.faults = []
        self.before_post = None
        self.hide_on_list = 0
        self.list_error = False
        self.mutate_on_create = None
        # An unrelated entry so the capability probe has a row to inspect.
        # seed=False is a brand-new Sure family (#96).
        seed and self._insert(
            {
                "account_id": OTHER_ACCOUNT,
                "date": "2023-12-31",
                "amount": "1.00",
                "nature": "expense",
                "currency": "USD",
                "name": "Seed",
            },
            None,
            None,
        )

    def _insert(self, params, source, external_id):
        amount = Decimal(params["amount"]).copy_abs()
        if params.get("nature") == "income":
            amount = -amount
        entry = {
            "id": str(uuid.uuid4()),
            "account": {"id": params["account_id"]},
            "date": params["date"],
            "currency": params.get("currency") or "USD",
            "amount_decimal": format(amount, "f"),
            "name": params["name"],
            "external_id": external_id,
            "source": source if external_id else "api",
        }
        self.entries.append(entry)
        return entry

    def keyed(self, external_id):
        return [e for e in self.entries if e["external_id"] == external_id]

    def render(self, entry, old_server=False):
        if self.old_server or old_server:
            return {
                k: v
                for k, v in entry.items()
                if k not in ("external_id", "source", "amount_decimal")
            }
        return dict(entry)

    # BaseClient surface used by TransactionsClient's idempotent path.
    def get_response(self, path, params=None):
        assert path == "/transactions"
        if self.list_error:
            return FakeResponse(503, {"error": "unavailable"})
        params = params or {}
        rows = self.entries
        if "account_id" in params:
            rows = [r for r in rows if r["account"]["id"] == params["account_id"]]
        if "start_date" in params:
            rows = [
                r
                for r in rows
                if params["start_date"] <= r["date"] <= params["end_date"]
            ]
        if self.hide_on_list and "account_id" in params:
            self.hide_on_list -= 1
            rows = [r for r in rows if not r["external_id"]]
        per_page = params.get("per_page", 25)
        page = params.get("page", 1)
        chunk = rows[(page - 1) * per_page : page * per_page]
        shape = {"old_server": True} if self.list_old_shape else {}
        return FakeResponse(
            200, {"transactions": [self.render(r, **shape) for r in chunk]}
        )

    def post_response(self, path, json=None):
        assert path == "/transactions"
        params = json["transaction"]
        self.posts.append(params)
        if self.before_post:
            self.before_post(params)
        fault = self.faults.pop(0) if self.faults else None
        if fault == "connect":
            error = requests.ConnectionError(
                requests.packages.urllib3.exceptions.MaxRetryError(
                    None,
                    "/",
                    reason=requests.packages.urllib3.exceptions.NewConnectionError(
                        None, "refused"
                    ),
                )
            )
            raise error
        if fault == "500":
            return FakeResponse(500, {"error": "internal_server_error"})
        if fault == "422":
            return FakeResponse(422, {"error": "validation_failed"})

        if fault == "timeout_after_unkeyed_write":
            self._insert(params, None, None)
            raise requests.ReadTimeout("read timed out")
        external_id = None if self.old_server else params.get("external_id")
        source = None if self.old_server else params.get("source")
        existing = [
            e
            for e in self.entries
            if external_id
            and e["external_id"] == external_id
            and e["source"] == source
            and e["account"]["id"] == params["account_id"]
        ]
        if existing:
            status, entry = 200, existing[0]
        else:
            status, entry = 201, self._insert(params, source, external_id)
            if self.mutate_on_create:
                self.mutate_on_create(entry)
        if fault == "timeout_after_write":
            raise requests.ReadTimeout("read timed out")
        return FakeResponse(status, self.render(entry))


@pytest.fixture(autouse=True)
def _quiet_logs(monkeypatch):
    monkeypatch.delenv("LOG_SENSITIVE", raising=False)


@pytest.fixture
def sure():
    return FakeSure()


@pytest.fixture
def client(sure):
    return TransactionsClient(sure, sleep=lambda _s: None, clock=lambda: 0.0)


def deliver(engine, client, canonical_id, **kwargs):
    kwargs.setdefault("text", TEXT)
    return dl.deliver_canonical(engine, client, canonical_id, SURE_ACCOUNT, **kwargs)


def recover(engine, client, sure, **kwargs):
    """``recover_deliveries``, asserting that it sent no POST."""
    before = len(sure.posts)
    report = dl.recover_deliveries(engine, client, **kwargs)
    assert len(sure.posts) == before, "recovery must never POST"
    return report


# ------------------------------------------------------------------ deliver


def test_intent_is_committed_before_the_post(engine, client, sure):
    canonical_id = make_canonical(engine)
    seen = []

    def check(params):
        row = prov.get_delivery(engine, canonical_id)
        seen.append((row.state, row.attempts))
        assert params["external_id"] == canonical_id
        assert params["source"] == SURE_SOURCE == "sure_sync"

    sure.before_post = check
    outcome = deliver(engine, client, canonical_id)

    assert seen == [("pending", 1)]
    assert outcome.status == dl.DeliveryStatus.DELIVERED
    assert outcome.posts == 1
    row = prov.get_delivery(engine, canonical_id)
    assert row.state == DeliveryState.SUCCEEDED
    assert row.remote_id == outcome.remote_id == sure.keyed(canonical_id)[0]["id"]


def test_payload_comes_from_the_canonical_row(engine, client, sure):
    canonical_id = make_canonical(engine, amount="25.50", day=9)
    deliver(engine, client, canonical_id)
    sent = sure.posts[0]
    assert sent["account_id"] == SURE_ACCOUNT
    assert sent["date"] == "2024-01-09"
    assert (sent["amount"], sent["nature"], sent["currency"]) == (
        "25.50",
        "income",
        "USD",
    )
    assert sent["name"] == "Synthetic Payee"
    # Sure stores an inflow as a negative entry amount.
    assert sure.keyed(canonical_id)[0]["amount_decimal"] == "-25.50"


@pytest.mark.parametrize("name", [None, "", "   "])
def test_missing_name_fails_closed_before_anything_is_written(
    engine, client, sure, name
):
    canonical_id = make_canonical(engine)
    with pytest.raises(dl.DeliveryInputError):
        deliver(engine, client, canonical_id, text=dl.DeliveryText(name=name))
    assert prov.get_delivery(engine, canonical_id) is None
    assert sure.posts == []


def test_unknown_canonical_is_refused(engine, client, sure):
    with pytest.raises(prov.ProvenanceError):
        deliver(engine, client, str(uuid.uuid4()))
    assert sure.posts == []


def test_unsupported_idempotency_sends_and_writes_nothing(engine):
    sure = FakeSure(old_server=True)
    client = TransactionsClient(sure, sleep=lambda _s: None)
    canonical_id = make_canonical(engine)

    outcome = deliver(engine, client, canonical_id)

    assert outcome.status == dl.DeliveryStatus.REFUSED
    assert outcome.state is None
    assert outcome.code == "sure_idempotency_unsupported:probe"
    assert sure.posts == []
    assert prov.get_delivery(engine, canonical_id) is None


def test_timeout_after_commit_is_ambiguous_then_recovered(engine, client, sure):
    canonical_id = make_canonical(engine)
    sure.faults = ["timeout_after_write"]

    outcome = deliver(engine, client, canonical_id)

    assert outcome.status == dl.DeliveryStatus.AMBIGUOUS
    assert outcome.state == DeliveryState.AMBIGUOUS
    assert prov.get_delivery(engine, canonical_id).state == "ambiguous"

    report = recover(engine, client, sure, **NOW_RECOVER)

    assert [i.action for i in report.items] == [dl.RecoveryAction.DELIVERED]
    row = prov.get_delivery(engine, canonical_id)
    assert row.state == DeliveryState.SUCCEEDED
    assert row.remote_id == sure.keyed(canonical_id)[0]["id"]
    assert len(sure.posts) == 1  # recovered by lookup, not by a re-POST


@pytest.mark.parametrize("fault", ["500", "timeout_after_write"])
def test_ambiguous_is_never_marked_failed(engine, client, sure, fault):
    canonical_id = make_canonical(engine)
    sure.faults = [fault]
    outcome = deliver(engine, client, canonical_id)
    assert outcome.status == dl.DeliveryStatus.AMBIGUOUS
    assert prov.get_delivery(engine, canonical_id).state == "ambiguous"
    assert len(sure.posts) == 1


def test_definite_no_write_is_failed_and_can_be_retried(engine, client, sure):
    canonical_id = make_canonical(engine)
    sure.faults = ["422"]

    outcome = deliver(engine, client, canonical_id)

    assert outcome.status == dl.DeliveryStatus.FAILED
    assert outcome.code == "failed:sure_api_error:422"
    row = prov.get_delivery(engine, canonical_id)
    assert row.state == DeliveryState.FAILED
    assert row.last_error_code == DeliveryErrorCode.HTTP_CLIENT_ERROR
    assert sure.keyed(canonical_id) == []

    retry = deliver(engine, client, canonical_id)
    assert retry.status == dl.DeliveryStatus.DELIVERED
    assert retry.attempt == 2
    assert len(sure.keyed(canonical_id)) == 1


def test_connect_failures_exhausted_are_failed(engine, client, sure):
    canonical_id = make_canonical(engine)
    sure.faults = ["connect"] * 3
    outcome = deliver(engine, client, canonical_id)
    assert outcome.status == dl.DeliveryStatus.FAILED
    assert outcome.posts == 3
    row = prov.get_delivery(engine, canonical_id)
    assert row.last_error_code == DeliveryErrorCode.CONNECTION_ERROR


def test_concurrent_delivery_sends_once(engine, client, sure):
    canonical_id = make_canonical(engine)
    raised = []

    def second_caller(_params):
        sure.before_post = None
        with pytest.raises(prov.IllegalDeliveryTransition):
            deliver(engine, client, canonical_id)
        raised.append(True)

    sure.before_post = second_caller
    outcome = deliver(engine, client, canonical_id)

    assert raised == [True]
    assert outcome.status == dl.DeliveryStatus.DELIVERED
    assert len(sure.posts) == 1
    assert len(sure.keyed(canonical_id)) == 1


def test_delivered_row_is_never_sent_again(engine, client, sure):
    canonical_id = make_canonical(engine)
    deliver(engine, client, canonical_id)
    with pytest.raises(prov.IllegalDeliveryTransition):
        deliver(engine, client, canonical_id)
    report = recover(engine, client, sure, **NOW_RECOVER)
    assert report.items == ()
    assert len(sure.posts) == 1


def test_client_exception_leaves_the_row_ambiguous(engine, client, sure):
    canonical_id = make_canonical(engine)

    def boom(_params):
        raise RuntimeError("bug after the request went out")

    sure.before_post = boom
    with pytest.raises(RuntimeError):
        deliver(engine, client, canonical_id)
    assert prov.get_delivery(engine, canonical_id).state == "ambiguous"


# ------------------------------------------------------------------- review


def test_evidence_mismatch_on_create_is_review_not_failed(engine, client, sure):
    canonical_id = make_canonical(engine)

    def edit(entry):
        entry["amount_decimal"] = "99.00"

    sure.mutate_on_create = edit
    outcome = deliver(engine, client, canonical_id)

    assert outcome.status == dl.DeliveryStatus.REVIEW
    assert outcome.code == "review:sure_replay_mismatch"
    row = prov.get_delivery(engine, canonical_id)
    assert row.state == DeliveryState.AMBIGUOUS
    assert row.last_error_code == DeliveryErrorCode.REVIEW_REQUIRED

    # Recovery finds the entry but it does not match: still review.
    report = recover(engine, client, sure, **NOW_RECOVER)
    assert [(i.action, i.reason) for i in report.items] == [
        (dl.RecoveryAction.REVIEW, "evidence_mismatch")
    ]
    assert report.items[0].mismatched_fields == ("amount",)
    assert prov.get_delivery(engine, canonical_id).state == "ambiguous"
    assert len(sure.posts) == 1


def test_existing_review_is_not_cleared_by_a_later_match(engine, client, sure):
    canonical_id = make_canonical(engine)
    sure.mutate_on_create = lambda entry: entry.update(amount_decimal="99.00")
    deliver(engine, client, canonical_id)
    sure.keyed(canonical_id)[0]["amount_decimal"] = "12.34"

    (item,) = recover(engine, client, sure, **NOW_RECOVER).items

    assert item.action == dl.RecoveryAction.REVIEW
    assert item.reason == "review_required"
    assert prov.get_delivery(engine, canonical_id).state == "ambiguous"


def test_review_row_is_not_resent_when_the_lookup_misses(engine, client, sure):
    canonical_id = make_canonical(engine)
    sure.mutate_on_create = lambda entry: entry.update(amount_decimal="99.00")
    deliver(engine, client, canonical_id)
    sure.hide_on_list = 1

    report = recover(engine, client, sure, **NOW_RECOVER)

    assert [(i.action, i.reason) for i in report.items] == [
        (dl.RecoveryAction.REVIEW, "review_required")
    ]
    assert len(sure.posts) == 1


def test_echo_mismatch_is_review_and_never_resent(engine, client, sure):
    canonical_id = make_canonical(engine)
    # The server answers like a current one on GET but ignores the key on POST.
    sure.mutate_on_create = lambda entry: entry.update(external_id=None, source="api")
    outcome = deliver(engine, client, canonical_id)
    assert outcome.code == "review:sure_idempotency_unsupported"
    assert outcome.status == dl.DeliveryStatus.REVIEW

    # A fresh client (new process) probes "supported" again; the stored
    # review marker still prevents a re-send that could duplicate the entry.
    fresh = TransactionsClient(sure, sleep=lambda _s: None)
    report = recover(engine, fresh, sure, **NOW_RECOVER)
    assert [i.action for i in report.items] == [dl.RecoveryAction.REVIEW]
    assert len(sure.posts) == 1


def test_remote_rename_still_matches_by_external_id(engine, client, sure):
    canonical_id = make_canonical(engine)
    sure.faults = ["timeout_after_write"]
    deliver(engine, client, canonical_id)
    sure.keyed(canonical_id)[0]["name"] = "Renamed in Sure"

    report = recover(engine, client, sure, **NOW_RECOVER)

    assert [i.action for i in report.items] == [dl.RecoveryAction.DELIVERED]
    assert prov.get_delivery(engine, canonical_id).state == "succeeded"
    assert len(sure.posts) == 1


def test_date_window_miss_is_review_and_not_resent(engine, client, sure):
    canonical_id = make_canonical(engine)
    sure.faults = ["timeout_after_write"]
    deliver(engine, client, canonical_id)
    sure.keyed(canonical_id)[0]["name"] = "Renamed in Sure"
    sure.hide_on_list = 1  # e.g. moved outside the lookup window

    report = recover(engine, client, sure, **NOW_RECOVER)

    assert [(i.action, i.reason) for i in report.items] == [
        (dl.RecoveryAction.REVIEW, "absent_unconfirmed")
    ]
    assert len(sure.posts) == 1
    assert len(sure.keyed(canonical_id)) == 1
    row = prov.get_delivery(engine, canonical_id)
    assert (row.state, row.attempts) == ("ambiguous", 1)

    # Once the lookup sees the entry again, it is confirmed by lookup.
    again = recover(engine, client, sure, **NOW_RECOVER)
    assert [i.action for i in again.items] == [dl.RecoveryAction.DELIVERED]
    assert prov.get_delivery(engine, canonical_id).state == "succeeded"
    assert len(sure.posts) == 1


# ------------------------------------------------------------------ recover


def test_crash_between_commit_and_send_is_left_for_review(engine, client, sure):
    canonical_id = make_canonical(engine)
    prov.begin_delivery(engine, canonical_id, SURE_ACCOUNT)  # then the crash

    report = recover(engine, client, sure, **NOW_RECOVER)

    (item,) = report.items
    assert (item.action, item.reason) == (
        dl.RecoveryAction.REVIEW,
        "absent_unconfirmed",
    )
    assert item.delivery is None
    assert sure.posts == []
    row = prov.get_delivery(engine, canonical_id)
    assert (row.state, row.attempts) == ("ambiguous", 1)

    # Running recovery again still sends nothing and keeps it for review.
    again = recover(engine, client, sure, **NOW_RECOVER)
    assert [i.action for i in again.items] == [dl.RecoveryAction.REVIEW]
    assert sure.posts == []


def test_crash_after_send_is_found_not_resent(engine, client, sure):
    canonical_id = make_canonical(engine)
    # The POST lands, then the process dies before recording the result.
    delivery = prov.begin_delivery(engine, canonical_id, SURE_ACCOUNT)
    tx = dl._transaction(dl._canonical(engine, canonical_id), SURE_ACCOUNT, TEXT)
    assert client.deliver_with_retry(tx, delivery.external_id).delivered
    assert prov.get_delivery(engine, canonical_id).state == "pending"

    report = recover(engine, client, sure, **NOW_RECOVER)

    assert [i.action for i in report.items] == [dl.RecoveryAction.DELIVERED]
    assert len(sure.posts) == 1


def test_lost_response_with_unkeyed_write_is_never_duplicated(engine, client, sure):
    canonical_id = make_canonical(engine)
    # Sure creates the entry but drops the key, then the response is lost.
    # The capability probe still sees a well-formed list.
    sure.faults = ["timeout_after_unkeyed_write"]

    outcome = deliver(engine, client, canonical_id)
    assert outcome.status == dl.DeliveryStatus.AMBIGUOUS
    assert client.supports_idempotency(refresh=True)

    report = recover(engine, client, sure, **NOW_RECOVER)

    assert [(i.action, i.reason) for i in report.items] == [
        (dl.RecoveryAction.REVIEW, "absent_unconfirmed")
    ]
    assert len(sure.posts) == 1
    ours = [e for e in sure.entries if e["account"]["id"] == SURE_ACCOUNT]
    assert len(ours) == 1 and ours[0]["external_id"] is None
    assert prov.get_delivery(engine, canonical_id).state == "ambiguous"
    with pytest.raises(prov.IllegalDeliveryTransition):
        deliver(engine, client, canonical_id)
    assert len(sure.posts) == 1


def test_ambiguous_row_cannot_be_resent_through_deliver(engine, client, sure):
    canonical_id = make_canonical(engine)
    sure.faults = ["500"]
    deliver(engine, client, canonical_id)
    assert prov.get_delivery(engine, canonical_id).state == "ambiguous"

    with pytest.raises(prov.IllegalDeliveryTransition):
        deliver(engine, client, canonical_id)

    assert len(sure.posts) == 1
    row = prov.get_delivery(engine, canonical_id)
    assert (row.state, row.attempts) == ("ambiguous", 1)


def test_recent_rows_are_left_to_their_running_delivery(engine, client, sure):
    canonical_id = make_canonical(engine)
    prov.begin_delivery(engine, canonical_id, SURE_ACCOUNT)

    report = recover(engine, client, sure)

    assert [(i.action, i.reason) for i in report.items] == [
        (dl.RecoveryAction.SKIPPED, "recent")
    ]
    assert prov.get_delivery(engine, canonical_id).state == "pending"
    later = recover(
        engine,
        client,
        sure,
        now=utc_now() + dl.DEFAULT_STALE_AFTER + timedelta(seconds=1),
    )
    assert [(i.action, i.reason) for i in later.items] == [
        (dl.RecoveryAction.REVIEW, "absent_unconfirmed")
    ]
    assert prov.get_delivery(engine, canonical_id).state == "ambiguous"
    assert sure.posts == []


def test_lookup_failure_leaves_the_row_ambiguous(engine, client, sure):
    canonical_id = make_canonical(engine)
    sure.faults = ["500"]
    deliver(engine, client, canonical_id)
    sure.list_error = True

    report = recover(engine, client, sure, **NOW_RECOVER)

    assert [(i.action, i.reason) for i in report.items] == [
        (dl.RecoveryAction.UNRESOLVED, "lookup_unknown")
    ]
    assert prov.get_delivery(engine, canonical_id).state == "ambiguous"
    assert len(sure.posts) == 1


def test_recovery_on_old_server_sends_nothing(engine):
    sure = FakeSure(old_server=True)
    client = TransactionsClient(sure, sleep=lambda _s: None)
    canonical_id = make_canonical(engine)
    prov.begin_delivery(engine, canonical_id, SURE_ACCOUNT)

    report = recover(engine, client, sure, **NOW_RECOVER)

    assert [i.action for i in report.items] != [dl.RecoveryAction.DELIVERED]
    assert prov.get_delivery(engine, canonical_id).state == "ambiguous"
    assert sure.posts == []


def test_lookup_on_server_without_keys_is_unknown(engine, client, sure):
    canonical_id = make_canonical(engine)
    prov.begin_delivery(engine, canonical_id, SURE_ACCOUNT)
    sure._insert(
        {
            "account_id": SURE_ACCOUNT,
            "date": "2024-01-02",
            "amount": "12.34",
            "nature": "expense",
            "currency": "USD",
            "name": "x",
        },
        None,
        None,
    )
    sure.old_server = True  # rows no longer carry external_id/source

    report = recover(engine, client, sure, **NOW_RECOVER)

    assert [(i.action, i.reason) for i in report.items] == [
        (dl.RecoveryAction.UNRESOLVED, "lookup_unknown")
    ]
    assert sure.posts == []


def test_failed_row_is_retried_only_by_deliver(engine, client, sure):
    canonical_id = make_canonical(engine)
    sure.faults = ["connect"] * 3
    deliver(engine, client, canonical_id)
    assert prov.get_delivery(engine, canonical_id).state == "failed"

    assert recover(engine, client, sure, **NOW_RECOVER).items == ()
    assert len(sure.posts) == 3

    retry = deliver(engine, client, canonical_id)
    assert (retry.status, retry.attempt, retry.posts) == (
        dl.DeliveryStatus.DELIVERED,
        2,
        1,
    )
    assert len(sure.keyed(canonical_id)) == 1


def test_repeated_recoveries_never_post(engine, client, sure):
    canonical_id = make_canonical(engine)
    sure.faults = ["timeout_after_write"]
    deliver(engine, client, canonical_id)
    for _ in range(3):
        sure.hide_on_list = 1
        report = recover(engine, client, sure, **NOW_RECOVER)
        assert [i.action for i in report.items] == [dl.RecoveryAction.REVIEW]

    final = recover(engine, client, sure, **NOW_RECOVER)

    assert [i.action for i in final.items] == [dl.RecoveryAction.DELIVERED]
    assert len(sure.posts) == 1
    assert len(sure.keyed(canonical_id)) == 1
    row = prov.get_delivery(engine, canonical_id)
    assert (row.state, row.attempts) == ("succeeded", 1)


def test_failed_remote_not_found_is_not_resent_by_recovery(engine, client, sure):
    canonical_id = make_canonical(engine)
    delivery = prov.begin_delivery(engine, canonical_id, SURE_ACCOUNT)
    prov.mark_ambiguous(engine, delivery.id, attempt=1)
    prov.mark_failed(engine, delivery.id, attempt=1, code="remote_not_found")

    report = recover(engine, client, sure, **NOW_RECOVER)

    assert report.items == ()
    with pytest.raises(prov.IllegalDeliveryTransition, match="requires reconciliation"):
        deliver(engine, client, canonical_id)
    assert sure.posts == []
    assert prov.get_delivery(engine, canonical_id).state == "failed"


def test_recovery_can_be_scoped_to_one_sure_account(engine, client, sure):
    canonical_id = make_canonical(engine)
    other_id = make_canonical(engine)
    prov.begin_delivery(engine, canonical_id, SURE_ACCOUNT)
    prov.begin_delivery(engine, other_id, OTHER_ACCOUNT)

    report = recover(engine, client, sure, sure_account_id=SURE_ACCOUNT, **NOW_RECOVER)

    assert [item.canonical_id for item in report.items] == [canonical_id]
    assert prov.get_delivery(engine, canonical_id).state == "ambiguous"
    assert prov.get_delivery(engine, other_id).state == "pending"


def test_other_failed_rows_are_not_touched_by_recovery(engine, client, sure):
    canonical_id = make_canonical(engine)
    sure.faults = ["422"]
    deliver(engine, client, canonical_id)
    report = recover(engine, client, sure, **NOW_RECOVER)
    assert report.items == ()
    assert len(sure.posts) == 1


def test_lookup_ignores_other_sources_and_accounts(engine, client, sure):
    canonical_id = make_canonical(engine)
    prov.begin_delivery(engine, canonical_id, SURE_ACCOUNT)
    # Same key under another source, and in another account: not ours.
    for account, source in ((SURE_ACCOUNT, "api"), (OTHER_ACCOUNT, SURE_SOURCE)):
        entry = sure._insert(
            {
                "account_id": account,
                "date": "2024-01-02",
                "amount": "12.34",
                "nature": "expense",
                "currency": "USD",
                "name": "x",
            },
            source,
            canonical_id,
        )
        entry["source"] = source

    report = recover(engine, client, sure, **NOW_RECOVER)

    assert [(i.action, i.reason) for i in report.items] == [
        (dl.RecoveryAction.REVIEW, "absent_unconfirmed")
    ]
    assert sure.posts == []
    assert prov.get_delivery(engine, canonical_id).state == "ambiguous"


# ------------------------------------------------------------- provenance


def test_mark_ambiguous_code_is_fixed_and_replaces_old_codes(engine):
    canonical_id = make_canonical(engine)
    delivery = prov.begin_delivery(engine, canonical_id, SURE_ACCOUNT)
    with pytest.raises(prov.ProvenanceError):
        prov.mark_ambiguous(engine, delivery.id, attempt=1, code="payee X")
    prov.mark_failed(engine, delivery.id, attempt=1, code="http_client_error")
    retry = prov.begin_delivery(engine, canonical_id, SURE_ACCOUNT)
    assert retry.last_error_code == "http_client_error"
    row = prov.mark_ambiguous(engine, delivery.id, attempt=2)
    assert row.last_error_code is None


def test_two_rows_with_our_key_are_review(engine, client, sure):
    canonical_id = make_canonical(engine)
    sure.faults = ["timeout_after_write"]
    deliver(engine, client, canonical_id)
    sure.entries.append(dict(sure.keyed(canonical_id)[0], id=str(uuid.uuid4())))

    report = recover(engine, client, sure, **NOW_RECOVER)

    (item,) = report.items
    assert (item.action, item.mismatched_fields) == (
        dl.RecoveryAction.REVIEW,
        ("duplicate",),
    )
    assert prov.get_delivery(engine, canonical_id).state == "ambiguous"


def test_default_log_has_no_identifiers_or_text(engine, client, sure, capsys):
    canonical_id = make_canonical(engine)
    sure.faults = ["timeout_after_write"]
    deliver(engine, client, canonical_id)
    recover(engine, client, sure, **NOW_RECOVER)
    remote_id = sure.keyed(canonical_id)[0]["id"]

    out = capsys.readouterr().out
    assert "delivery.deliver status=ambiguous" in out
    assert "delivery.recover item action=delivered reason=found" in out
    for secret in (canonical_id, remote_id, SURE_ACCOUNT, "Synthetic Payee", "12.34"):
        assert secret not in out


# ----------------------------------------------- bootstrap write (issue #96)


def _empty_client(**kwargs):
    sure = FakeSure(seed=False, **kwargs)
    return sure, TransactionsClient(sure, sleep=lambda _s: None, clock=lambda: 0.0)


def _txn(**overrides):
    values = {
        "account_id": SURE_ACCOUNT,
        "date": "2024-01-02",
        "amount": "12.34",
        "name": "Synthetic Payee",
        "nature": "expense",
        "currency": "USD",
    }
    values.update(overrides)
    return Transaction(**values)


def test_supports_idempotency_never_grants_a_bootstrap():
    sure, client = _empty_client()
    assert client.supports_idempotency() is False
    assert sure.posts == []


def test_empty_family_bootstraps_then_continues_normally():
    sure, client = _empty_client()

    first = client.deliver_with_retry(_txn(), "key-1", attempts=3)
    second = client.deliver_with_retry(_txn(amount="5.00"), "key-2")

    assert first.state == "created" and first.attempts == 1
    assert second.state == "created"
    assert len(sure.posts) == 2
    assert client.supports_idempotency() is True


def test_bootstrap_whose_reprobe_lacks_keys_is_review_and_revokes():
    sure, client = _empty_client()
    sure.list_old_shape = True  # server ignored the key: list shows no keys

    first = client.deliver_with_retry(_txn(), "key-1")
    later = client.deliver_with_retry(_txn(amount="5.00"), "key-2")

    assert first.state == "review:sure_idempotency_unsupported"
    assert first.remote_id
    assert later.state == "failed:sure_idempotency_unsupported:probe"
    assert len(sure.posts) == 1
    assert client.supports_idempotency() is False


def test_ambiguous_bootstrap_is_not_resent_and_not_repeated():
    sure, client = _empty_client()
    sure.faults = ["500"]

    first = client.deliver_with_retry(_txn(), "key-1", attempts=3)
    same_key = client.deliver_with_retry(_txn(), "key-1", attempts=3)
    other_key = client.deliver_with_retry(_txn(amount="5.00"), "key-2")

    assert first.state == "ambiguous" and first.attempts == 1
    assert same_key.state == "failed:sure_idempotency_unsupported:probe"
    assert other_key.state == "failed:sure_idempotency_unsupported:probe"
    assert len(sure.posts) == 1


def test_ambiguous_bootstrap_that_landed_is_seen_by_the_next_probe_only():
    sure, client = _empty_client()
    sure.faults = ["timeout_after_write"]

    first = client.deliver_with_retry(_txn(), "key-1", attempts=3)
    assert first.state == "ambiguous" and first.attempts == 1

    # No second bootstrap: the family is no longer empty, so the ordinary
    # probe decides (a keyed row is visible, so the contract is confirmed).
    other = client.deliver_with_retry(_txn(amount="5.00"), "key-2")
    assert other.state == "created"
    assert len(sure.posts) == 2


def test_bootstrap_has_no_connect_retry_and_a_later_bootstrap_is_allowed():
    sure, client = _empty_client()
    sure.faults = ["connect", "422"]

    first = client.deliver_with_retry(_txn(), "key-1", attempts=3)
    assert first.state == "failed:sure_api_error:connection"
    assert first.attempts == 1 and len(sure.posts) == 1

    second = client.deliver_with_retry(_txn(), "key-1", attempts=3)
    assert second.state == "failed:sure_api_error:422"
    assert second.attempts == 1 and len(sure.posts) == 2

    third = client.deliver_with_retry(_txn(), "key-1", attempts=3)
    assert third.state == "created"
    assert client.supports_idempotency() is True


def test_invalid_transaction_does_not_spend_the_bootstrap():
    sure, client = _empty_client()

    bad = client.deliver_with_retry(_txn(name=""), "key-1")
    good = client.deliver_with_retry(_txn(), "key-1")

    assert bad.state == "failed:invalid_transaction" and bad.attempts == 0
    assert good.state == "created"


def test_concurrent_caller_is_refused_while_a_bootstrap_is_in_flight():
    sure, client = _empty_client()
    seen = []

    def during_post(_params):
        seen.append(client.deliver_with_retry(_txn(amount="5.00"), "key-2"))
        with client.idempotency_gate() as gate:
            seen.append(gate.mode)

    sure.before_post = during_post

    first = client.deliver_with_retry(_txn(), "key-1")

    assert first.state == "created"
    assert seen[0].state == "failed:sure_idempotency_unsupported:probe"
    assert seen[0].attempts == 0
    assert seen[1] == "refused"
    assert len(sure.posts) == 1


def test_an_unused_bootstrap_gate_frees_the_slot():
    sure, client = _empty_client()

    with client.idempotency_gate() as gate:
        assert gate.mode == "bootstrap"
    with client.idempotency_gate() as again:
        assert again.mode == "bootstrap"
    assert sure.posts == []


def test_a_bootstrap_gate_sends_only_once():
    sure, client = _empty_client()
    sure.faults = ["500"]

    with client.idempotency_gate() as gate:
        first = client.deliver_with_retry(_txn(), "key-1", gate=gate)
        again = client.deliver_with_retry(_txn(), "key-1", gate=gate)

    assert first.state == "ambiguous"
    assert again.state == "failed:sure_idempotency_unsupported:probe"
    assert len(sure.posts) == 1


def test_create_idempotent_can_bootstrap_too():
    sure, client = _empty_client()

    result = client.create_idempotent(_txn(), "key-1")

    assert result.status == "created"
    assert client.supports_idempotency() is True


@pytest.mark.parametrize(
    "reason", ["missing_keys", "malformed", "error", "amount_not_fixed_point"]
)
def test_other_unsupported_reasons_never_bootstrap(reason):
    sure = FakeSure()
    client = TransactionsClient(sure, sleep=lambda _s: None, clock=lambda: 0.0)
    if reason == "missing_keys":
        sure.old_server = True
    elif reason == "amount_not_fixed_point":
        sure.entries[0]["amount_decimal"] = "1e2"
    elif reason == "error":
        sure.list_error = True
    else:
        sure.get_response = lambda *_a, **_k: FakeResponse(200, {"transactions": 7})

    result = client.deliver_with_retry(_txn(), "key-1")

    assert result.state == "failed:sure_idempotency_unsupported:probe"
    assert sure.posts == []


def test_empty_family_bootstrap_through_deliver_canonical(engine):
    sure, client = _empty_client()
    first, second = make_canonical(engine), make_canonical(engine, day=3)

    one = deliver(engine, client, first)
    two = deliver(engine, client, second)

    assert one.status == dl.DeliveryStatus.DELIVERED and one.posts == 1
    assert two.status == dl.DeliveryStatus.DELIVERED
    assert len(sure.posts) == 2


def test_ambiguous_bootstrap_through_deliver_canonical_blocks_the_rest(engine):
    sure, client = _empty_client()
    sure.faults = ["500"]
    first, second = make_canonical(engine), make_canonical(engine, day=3)

    one = deliver(engine, client, first)
    two = deliver(engine, client, second)

    assert one.status == dl.DeliveryStatus.AMBIGUOUS
    assert two.status == dl.DeliveryStatus.REFUSED
    assert prov.get_delivery(engine, second) is None
    assert len(sure.posts) == 1


def test_ambiguous_bootstrap_row_is_never_resent_by_deliver(engine):
    sure, client = _empty_client()
    sure.faults = ["timeout_after_write"]
    canonical_id = make_canonical(engine)

    one = deliver(engine, client, canonical_id)
    assert one.status == dl.DeliveryStatus.AMBIGUOUS
    with pytest.raises(prov.IllegalDeliveryTransition):
        deliver(engine, client, canonical_id)
    assert len(sure.posts) == 1


def test_failed_bootstrap_through_deliver_canonical_can_be_retried(engine):
    sure, client = _empty_client()
    sure.faults = ["connect"]
    canonical_id = make_canonical(engine)

    one = deliver(engine, client, canonical_id)
    two = deliver(engine, client, canonical_id)

    assert one.status == dl.DeliveryStatus.FAILED and one.posts == 1
    assert two.status == dl.DeliveryStatus.DELIVERED


def test_reprobe_without_keys_through_deliver_canonical_is_review(engine):
    sure, client = _empty_client()
    sure.list_old_shape = True
    first, second = make_canonical(engine), make_canonical(engine, day=3)

    one = deliver(engine, client, first)
    two = deliver(engine, client, second)

    assert one.status == dl.DeliveryStatus.REVIEW
    assert two.status == dl.DeliveryStatus.REFUSED
    assert len(sure.posts) == 1
