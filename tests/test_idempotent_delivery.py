"""Idempotent Sure delivery (#7): probe, create_idempotent and retries.

``IdempotentSure`` is a mock transport that models the Sure contract in
we-promise/sure ``Api::V1::TransactionsController#create`` and the
``api/v1/transactions`` jbuilder views: entries are unique per
(account, source, external_id); a repeat returns 200 with the existing entry,
a new one 201; ``source`` defaults to "api" and needs an external_id; the
idempotent lookup runs before validation; a concurrent insert that loses the
unique index race returns the winner (``RecordNotUnique`` rescue). The
``old_server`` mode drops the unpermitted params like older Sure releases.
"""

from __future__ import annotations

import json
import threading
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from email.utils import format_datetime
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from core.clients.api_client import ApiClient
from core.clients.transactions_client import SURE_SOURCE, TransactionsClient
from core.helpers.errors import (
    INVALID_TRANSACTION,
    LEGACY_ERROR,
    SURE_IDEMPOTENCY_NOT_CONFIRMED,
    SURE_IDEMPOTENCY_UNSUPPORTED,
    delivery_failed,
    is_safe_delivery_state,
    is_safe_error_code,
    sanitize_stored_error,
)
from core.models.creation_result import (
    AMBIGUOUS,
    CREATED,
    EXISTING,
    FAILED,
    CreationResult,
)
from core.models.transaction import Transaction

API_URL = "https://sure.invalid/api/v1"
TEST_API_KEY = "synthetic-test-key"
ACCOUNT = "synthetic-account-0001"
OTHER_ACCOUNT = "synthetic-account-0002"
PAYEE = "Example Bakery Unique Payee"
AMOUNT = "43.21"
EXTERNAL_ID = "8d0f7d1e-0000-4000-8000-00000000c0de"
SEED_ENTRY = {
    "account_id": ACCOUNT,
    "name": "Seed entry",
    "amount_decimal": "1.0000",
    "external_id": None,
    "source": None,
}


class RecordNotUnique(Exception):
    pass


def _response(status, body=None, headers=None):
    response = requests.Response()
    response.status_code = status
    response.encoding = "utf-8"
    response._content = b"" if body is None else json.dumps(body).encode()
    response.headers.update(headers or {})
    return response


class IdempotentSure:
    """Mock transport, not the application's delivery code."""

    def __init__(self, old_server=False, drop_on_create=False, seed=True):
        # old_server: rows have no external_id/source/amount_decimal keys and
        # create ignores the params. drop_on_create: the list exposes the
        # keys but create still ignores the params (probe passes, echo fails).
        self.old_server = old_server
        self.drop_on_create = drop_on_create
        self.entries = [dict(SEED_ENTRY, id=str(uuid.uuid4()))] if seed else []
        self.posts = []
        self.gets = 0
        # Scripted faults for the next POSTs, consumed in order.
        self.faults = []
        # Called between the idempotent lookup and the insert (race window).
        self.before_insert = None
        self.list_status = 200
        self._index = threading.Lock()

    # -- transport -----------------------------------------------------------

    def send(self, request):
        url = urlsplit(request.url)
        assert url.netloc == "sure.invalid"
        assert request.headers["X-Api-Key"] == TEST_API_KEY
        if request.method == "GET" and url.path == "/api/v1/transactions":
            self.gets += 1
            if self.list_status != 200:
                return _response(self.list_status, {"error": "internal_server_error"})
            per_page = int(parse_qs(url.query).get("per_page", ["25"])[0])
            rows = [self.render(e) for e in self.entries[:per_page]]
            return _response(200, {"transactions": rows, "pagination": {}})
        if request.method == "POST" and url.path == "/api/v1/transactions":
            payload = json.loads(request.body)
            self.posts.append(payload)
            fault = self.faults.pop(0) if self.faults else None
            if fault == "timeout_before":
                raise requests.ReadTimeout("synthetic timeout")
            if fault == "connection":
                raise requests.ConnectionError("synthetic connection reset")
            if isinstance(fault, tuple) and fault[0] in (429, 503):
                return _response(fault[0], {"error": "busy"}, fault[1])
            status, body = self.create(payload["transaction"])
            if fault == "timeout_after_commit":
                raise requests.ReadTimeout("synthetic timeout after commit")
            if fault == "500_after_commit":
                return _response(500, {"error": "internal_server_error"})
            return _response(status, body)
        pytest.fail(f"Unexpected Sure request: {request.method} {url.path}")

    # -- Sure semantics ------------------------------------------------------

    def create(self, params):
        if not params.get("account_id"):
            return 422, {"error": "validation_failed"}
        external_id = params.get("external_id") or None
        source = params.get("source") or None
        if self.old_server or self.drop_on_create:
            external_id = source = None
        if source and not external_id:
            return 422, {"error": "validation_failed"}
        keyed = external_id is not None
        source = (source or "api") if keyed else None
        account = params["account_id"]

        if keyed and (existing := self.find(account, source, external_id)):
            return 200, self.render(existing)
        if params.get("category_id") == "unknown":
            return 422, {"error": "validation_failed"}
        if self.before_insert:
            self.before_insert()
        try:
            entry = self.insert(params, account, source, external_id)
        except RecordNotUnique:
            return 200, self.render(self.find(account, source, external_id))
        return 201, self.render(entry)

    def find(self, account, source, external_id):
        for entry in self.entries:
            if (entry["account_id"], entry["source"], entry["external_id"]) == (
                account,
                source,
                external_id,
            ):
                return entry
        return None

    def insert(self, params, account, source, external_id):
        with self._index:  # unique index (account_id, source, external_id)
            if external_id is not None and self.find(account, source, external_id):
                raise RecordNotUnique()
            magnitude = Decimal(params["amount"]).copy_abs()
            signed = -magnitude if params.get("nature") == "income" else magnitude
            entry = {
                "id": str(uuid.uuid4()),
                "account_id": account,
                "name": params["name"],
                "amount_decimal": format(signed.quantize(Decimal("0.0001")), "f"),
                "external_id": external_id,
                "source": source,
            }
            self.entries.append(entry)
            return entry

    def render(self, entry):
        row = {
            "id": entry["id"],
            "entry_id": entry["id"],
            "name": entry["name"],
            "amount": f"${entry['amount_decimal']}",
            "account": {"id": entry["account_id"], "name": "Example"},
        }
        if not self.old_server:
            row.update(
                amount_decimal=entry["amount_decimal"],
                external_id=entry["external_id"],
                source=entry["source"],
            )
        return row

    def keyed_entries(self, external_id=EXTERNAL_ID):
        return [e for e in self.entries if e["external_id"] == external_id]


@pytest.fixture(autouse=True)
def _default_logging(monkeypatch):
    monkeypatch.delenv("LOG_SENSITIVE", raising=False)


@pytest.fixture
def sure(monkeypatch):
    stub = IdempotentSure()

    def send(_session, request, **_options):
        return stub.send(request)

    monkeypatch.setattr(requests.sessions.Session, "send", send)
    return stub


class FakeTime:
    def __init__(self, now=1_800_000_000.0):
        self.now = now
        self.sleeps = []

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def clock(self):
        return self.now


@pytest.fixture
def fake_time():
    return FakeTime()


@pytest.fixture
def client(sure, fake_time):
    api = ApiClient(API_URL, TEST_API_KEY)
    return TransactionsClient(api, sleep=fake_time.sleep, clock=fake_time.clock)


def txn(account=ACCOUNT, **overrides):
    values = {
        "account_id": account,
        "date": "2026-01-05",
        "amount": AMOUNT,
        "name": PAYEE,
        "nature": "expense",
        "currency": "USD",
    }
    values.update(overrides)
    return Transaction(**values)


# -- probe ---------------------------------------------------------------------


def test_probe_true_on_current_server_and_cached(client, sure):
    assert client.supports_idempotency() is True
    assert client.supports_idempotency() is True
    assert sure.gets == 1


def test_probe_false_on_old_server(client, sure):
    sure.old_server = True
    assert client.supports_idempotency() is False
    assert client.supports_idempotency() is False
    assert sure.gets == 1  # a definite "no" is cached too


def test_probe_fails_closed_on_empty_list_and_errors_without_caching(client, sure):
    sure.entries.clear()
    assert client.supports_idempotency() is False
    sure.list_status = 500
    assert client.supports_idempotency() is False
    sure.list_status = 200
    sure.entries.append(dict(SEED_ENTRY, id="seed"))
    assert client.supports_idempotency() is True
    assert sure.gets == 3


@pytest.mark.parametrize(
    "amount_decimal", [None, 12.5, "1.2E+3", "$1.00", "1,00"], ids=repr
)
def test_probe_requires_fixed_point_amount_decimal(client, sure, amount_decimal):
    sure.entries[0]["amount_decimal"] = amount_decimal
    assert client.supports_idempotency() is False


@pytest.mark.parametrize("missing", ["external_id", "source", "amount_decimal"])
def test_probe_requires_each_key(client, sure, monkeypatch, missing):
    render = sure.render

    def without(entry):
        row = render(entry)
        row.pop(missing)
        return row

    monkeypatch.setattr(sure, "render", without)
    assert client.supports_idempotency() is False


# -- create_idempotent -----------------------------------------------------------


def test_create_then_existing(client, sure):
    first = client.create_idempotent(txn(), EXTERNAL_ID)
    assert first.status == CREATED
    assert first.is_successful and not first.is_duplicate
    assert first.remote_id

    second = client.create_idempotent(txn(), EXTERNAL_ID)
    assert second.status == EXISTING
    assert second.is_successful and second.is_duplicate
    assert second.remote_id == first.remote_id
    assert len(sure.keyed_entries()) == 1

    sent = sure.posts[0]["transaction"]
    assert sent["external_id"] == EXTERNAL_ID
    assert sent["source"] == SURE_SOURCE == "sure_sync"
    assert sent["amount"] == AMOUNT


def test_same_external_id_in_another_account_is_a_separate_entry(client, sure):
    assert client.create_idempotent(txn(), EXTERNAL_ID).status == CREATED
    other = client.create_idempotent(txn(account=OTHER_ACCOUNT), EXTERNAL_ID)
    assert other.status == CREATED
    assert len(sure.keyed_entries()) == 2


def test_echo_mismatch_is_a_hard_failure(client, sure):
    sure.drop_on_create = True  # list exposes the keys, create ignores them
    result = client.create_idempotent(txn(), EXTERNAL_ID)
    assert result.status == FAILED
    assert result.code == SURE_IDEMPOTENCY_UNSUPPORTED
    assert not result.is_successful
    assert result.remote_id  # so the stray entry can be found
    # The probe verdict is revoked: nothing more is sent.
    again = client.create_idempotent(txn(), EXTERNAL_ID)
    assert again.code == SURE_IDEMPOTENCY_NOT_CONFIRMED
    assert len(sure.posts) == 1


def test_echo_mismatch_is_not_retried(client, sure, fake_time):
    sure.drop_on_create = True
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, attempts=5)
    assert result.state == f"failed:{SURE_IDEMPOTENCY_UNSUPPORTED}"
    assert result.attempts == 1
    assert len(sure.posts) == 1
    assert fake_time.sleeps == []


def test_refuses_to_send_to_old_server(client, sure):
    sure.old_server = True
    result = client.create_idempotent(txn(), EXTERNAL_ID)
    assert result.status == FAILED
    assert result.code == SURE_IDEMPOTENCY_NOT_CONFIRMED
    delivery = client.deliver_with_retry(txn(), EXTERNAL_ID)
    assert delivery.state == "failed:sure_idempotency_unsupported:probe"
    assert delivery.attempts == 0
    assert not delivery.delivered
    assert sure.posts == []


@pytest.mark.parametrize("external_id", ["", "   ", " padded ", None, 42])
def test_refuses_blank_or_odd_external_id(client, sure, external_id):
    result = client.create_idempotent(txn(), external_id)
    assert result.status == FAILED
    assert result.code == INVALID_TRANSACTION
    assert sure.posts == []


def test_refuses_invalid_amount_locally(client, sure):
    delivery = client.deliver_with_retry(txn(amount="0.00001"), EXTERNAL_ID)
    assert delivery.state == f"failed:{INVALID_TRANSACTION}"
    assert sure.posts == []


# -- retries ---------------------------------------------------------------------


def test_timeout_after_commit_then_retry_returns_existing(client, sure, fake_time):
    sure.faults = ["timeout_after_commit"]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, attempts=3, backoff=2)
    assert result.state == "existing"
    assert result.delivered
    assert result.attempts == 2
    assert len(sure.keyed_entries()) == 1
    assert result.remote_id == sure.keyed_entries()[0]["id"]
    assert fake_time.sleeps == [2]
    ids = {p["transaction"]["external_id"] for p in sure.posts}
    assert ids == {EXTERNAL_ID}


def test_repeated_ambiguous_failures_then_success(client, sure, fake_time):
    sure.faults = [
        "timeout_after_commit",
        "500_after_commit",
        "connection",
        "timeout_before",
    ]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, attempts=5, backoff=1)
    assert result.state == "existing"
    assert result.attempts == 5
    assert fake_time.sleeps == [1, 2, 4, 8]
    assert len(sure.keyed_entries()) == 1


def test_exhausted_retries_are_ambiguous(client, sure, fake_time):
    sure.faults = ["timeout_before"] * 3
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, attempts=3)
    assert result.state == "ambiguous"
    assert not result.delivered
    assert result.attempts == 3
    assert sure.keyed_entries() == []
    assert is_safe_delivery_state(result.state)


def test_validation_error_is_not_retried(client, sure, fake_time):
    result = client.deliver_with_retry(
        txn(category_id="unknown"), EXTERNAL_ID, attempts=3
    )
    assert result.state == "failed:sure_api_error:422"
    assert result.attempts == 1
    assert len(sure.posts) == 1
    assert fake_time.sleeps == []


def test_4xx_after_timeout_is_a_definite_failure(client, sure, fake_time):
    sure.faults = ["timeout_before"]
    result = client.deliver_with_retry(txn(category_id="unknown"), EXTERNAL_ID)
    assert result.state == "failed:sure_api_error:422"
    assert result.attempts == 2


def test_429_honours_retry_after_seconds(client, sure, fake_time):
    sure.faults = [(429, {"Retry-After": "7"})]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, backoff=1)
    assert result.state == "created"
    assert fake_time.sleeps == [7]
    assert len(sure.keyed_entries()) == 1


def test_429_honours_retry_after_http_date(client, sure, fake_time):
    when = datetime.fromtimestamp(fake_time.now + 12, UTC)
    sure.faults = [(429, {"Retry-After": format_datetime(when, usegmt=True)})]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, backoff=1)
    assert result.state == "created"
    assert fake_time.sleeps == [12]


def test_429_retry_after_beyond_cap_stops(client, sure, fake_time):
    sure.faults = [(429, {"Retry-After": "3600"})]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, max_retry_after=60)
    assert result.state == "failed:sure_api_error:429"
    assert result.attempts == 1
    assert fake_time.sleeps == []
    assert sure.keyed_entries() == []


def test_429_after_timeout_stays_ambiguous(client, sure, fake_time):
    sure.faults = ["timeout_after_commit", (429, {}), (429, {})]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, attempts=3, backoff=1)
    assert result.state == "ambiguous"
    assert fake_time.sleeps == [1, 2]


def test_503_retry_after_and_callable_backoff(client, sure, fake_time):
    sure.faults = [(503, {"Retry-After": "3"}), (503, {})]
    result = client.deliver_with_retry(
        txn(), EXTERNAL_ID, attempts=3, backoff=lambda attempt: 0.5 * attempt
    )
    assert result.state == "created"
    assert fake_time.sleeps == [3, 1.0]


def test_concurrent_delivery_creates_one_entry(client, sure):
    assert client.supports_idempotency()
    # Both requests pass the idempotent lookup before either inserts, so the
    # loser hits the unique index and gets the winner back (200).
    barrier = threading.Barrier(2, timeout=5)
    sure.before_insert = barrier.wait
    results = [None, None]

    def deliver(slot):
        results[slot] = client.deliver_with_retry(txn(), EXTERNAL_ID)

    threads = [threading.Thread(target=deliver, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert sorted(r.state for r in results) == ["created", "existing"]
    assert len(sure.keyed_entries()) == 1
    assert results[0].remote_id == results[1].remote_id


def test_create_transaction_path_is_unchanged(sure):
    # The worker's path still uses the legacy create(): no idempotency keys.
    sure.entries.clear()
    result = ApiClient(API_URL, TEST_API_KEY).create_transaction(txn())
    assert isinstance(result, CreationResult)
    assert result.status == CREATED
    assert "external_id" not in sure.posts[0]["transaction"]
    assert "source" not in sure.posts[0]["transaction"]


# -- grammar and output ------------------------------------------------------------


def test_delivery_states_and_codes_fit_the_closed_grammar():
    for code in (
        SURE_IDEMPOTENCY_UNSUPPORTED,
        SURE_IDEMPOTENCY_NOT_CONFIRMED,
        INVALID_TRANSACTION,
    ):
        assert is_safe_error_code(code)
        assert sanitize_stored_error(code) == code
        assert is_safe_delivery_state(delivery_failed(code))
    for state in ("created", "existing", "ambiguous", "failed:sure_api_error:429"):
        assert is_safe_delivery_state(state)
    for state in (
        "failed:",
        "failed:-",
        "failed:sure_idempotency_unsupported: free text",
        f"failed:{PAYEE}",
        "created ",
        "pending",
        None,
    ):
        assert not is_safe_delivery_state(state)
    assert delivery_failed(f"oops {PAYEE}") == "failed:internal_error"
    assert sanitize_stored_error("sure_idempotency_unsupported:x") == LEGACY_ERROR


SENSITIVE = (PAYEE, "Unique Payee", AMOUNT, ACCOUNT, EXTERNAL_ID, "sure.invalid")


def _run_every_path(client, sure):
    sure.faults = [
        "timeout_after_commit",
        "500_after_commit",
        (429, {"Retry-After": "1"}),
    ]
    client.deliver_with_retry(txn(), EXTERNAL_ID, attempts=4)
    client.deliver_with_retry(txn(category_id="unknown"), EXTERNAL_ID + "-2")
    sure.faults = ["timeout_before"] * 2
    client.deliver_with_retry(txn(), EXTERNAL_ID + "-3", attempts=2)
    sure.drop_on_create = True
    client.create_idempotent(txn(), EXTERNAL_ID + "-4")
    client.create_idempotent(txn(), EXTERNAL_ID + "-5")


def test_no_sensitive_values_on_stdout_or_stderr(client, sure, capfd):
    _run_every_path(client, sure)
    out, err = capfd.readouterr()
    assert "txn.deliver retry attempt=2 reason=timeout" in out
    assert "txn.deliver existing attempt=4" in out
    assert "txn.deliver failed code=sure_api_error:422" in out
    assert "txn.deliver refused code=sure_idempotency_unsupported:probe" in out
    for value in SENSITIVE:
        assert value not in out, f"{value!r} leaked to stdout"
        assert value not in err, f"{value!r} leaked to stderr"


def test_sensitive_details_only_with_log_sensitive(client, sure, capfd, monkeypatch):
    monkeypatch.setenv("LOG_SENSITIVE", "true")
    client.deliver_with_retry(txn(), EXTERNAL_ID)
    out, _err = capfd.readouterr()
    assert PAYEE in out
    assert "External ID:" in out


def test_create_idempotent_does_not_retry_and_reports_ambiguous(client, sure):
    sure.faults = ["timeout_after_commit"]
    result = client.create_idempotent(txn(), EXTERNAL_ID)
    assert result.status == AMBIGUOUS
    assert result.code == "sure_api_error:timeout"
    assert not result.is_successful
    assert len(sure.posts) == 1
    # Resolving it is a retry with the same key.
    assert client.create_idempotent(txn(), EXTERNAL_ID).status == EXISTING
