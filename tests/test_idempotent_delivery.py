"""Idempotent Sure delivery (#7): probe, create_idempotent and retries.

``IdempotentSure`` is a mock transport that models the Sure contract in
we-promise/sure ``Api::V1::TransactionsController#create`` and the
``api/v1/transactions`` jbuilder views: entries are unique per
(account, source, external_id); a repeat returns 200 with the existing entry,
a new one 201; ``source`` defaults to "api" and needs an external_id; the
idempotent lookup runs before validation; a concurrent insert that loses the
unique index race returns the winner (``RecordNotUnique`` rescue). The
``old_server`` mode drops the unpermitted params like older Sure releases.

It replaces ``HTTPAdapter.send`` (not ``Session.send``) so requests' own
redirect handling still runs and ``allow_redirects`` is really exercised.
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
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError

from core.clients.api_client import ApiClient
from core.clients.transactions_client import (
    SURE_SOURCE,
    TransactionsClient,
    _parse_retry_after,
    final_delivery_state,
)
from core.helpers.errors import (
    INVALID_TRANSACTION,
    LEGACY_ERROR,
    SURE_IDEMPOTENCY_NOT_CONFIRMED,
    SURE_IDEMPOTENCY_UNSUPPORTED,
    SURE_REPLAY_MISMATCH,
    delivery_failed,
    delivery_review,
    is_safe_delivery_state,
    is_safe_error_code,
    sanitize_stored_error,
)
from core.models.creation_result import (
    AMBIGUOUS,
    CREATED,
    EXISTING,
    FAILED,
    REVIEW,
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
    "date": "2025-12-31",
    "currency": "USD",
    "amount_decimal": "1.0000",
    "external_id": None,
    "source": None,
}


class RecordNotUnique(Exception):
    pass


def _response(request, status, body=None, headers=None):
    response = requests.Response()
    response.status_code = status
    response.encoding = "utf-8"
    if body is None:
        response._content = b""
    elif isinstance(body, str):
        # An intermediary's page (proxy, load balancer).
        response._content = body.encode()
        response.headers["Content-Type"] = "text/html"
    else:
        # Rails' render json: sets this content type.
        response._content = json.dumps(body).encode()
        response.headers["Content-Type"] = "application/json; charset=utf-8"
    response._content_consumed = True
    response.headers.update(headers or {})
    response.request = request
    response.url = request.url
    return response


def _refused(url):
    reason = NewConnectionError(None, "synthetic connection refused")
    return requests.ConnectionError(MaxRetryError(None, url, reason))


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
        # Every request seen: (host, method, carried the API key).
        self.requests = []
        # Scripted faults for the next POSTs, consumed in order.
        self.faults = []
        # Keys overwritten in POST response bodies (a misbehaving server).
        self.response_patch = {}
        # Called between the idempotent lookup and the insert (race window).
        self.before_insert = None
        self.list_status = 200
        self.list_headers = {}
        self._index = threading.Lock()

    # -- transport -----------------------------------------------------------

    def send(self, request):
        url = urlsplit(request.url)
        self.requests.append(
            (url.netloc, request.method, "X-Api-Key" in request.headers)
        )
        if url.netloc != "sure.invalid":
            # Somewhere a redirect might point: accepts anything.
            return _response(request, 201, {"id": "elsewhere"})
        assert request.headers["X-Api-Key"] == TEST_API_KEY
        if request.method == "GET" and url.path == "/api/v1/transactions":
            self.gets += 1
            if self.list_status != 200:
                return _response(
                    request, self.list_status, {"error": "x"}, self.list_headers
                )
            per_page = int(parse_qs(url.query).get("per_page", ["25"])[0])
            rows = [self.render(e) for e in self.entries[:per_page]]
            return _response(request, 200, {"transactions": rows, "pagination": {}})
        if request.method == "POST" and url.path == "/api/v1/transactions":
            return self.post(request)
        pytest.fail(f"Unexpected Sure request: {request.method} {url.path}")

    def post(self, request):
        payload = json.loads(request.body)
        self.posts.append(payload)
        fault = self.faults.pop(0) if self.faults else None
        # Faults that happen before the controller runs.
        if fault == "connect_timeout":
            raise requests.ConnectTimeout("synthetic connect timeout")
        if fault == "refused":
            raise _refused(request.url)
        if fault == "read_timeout_before":
            raise requests.ReadTimeout("synthetic timeout")
        if isinstance(fault, tuple) and fault[0] == "status":
            # ("status", code, headers[, body]): answered without processing.
            status, headers = fault[1], fault[2]
            body = fault[3] if len(fault) > 3 else {"error": "x"}
            return _response(request, status, body, headers)
        status, body = self.create(payload["transaction"])
        # Faults that happen after the controller committed.
        if isinstance(fault, tuple) and fault[0] == "after":
            # ("after", code, headers): processed, then answered with code.
            return _response(request, fault[1], {"error": "x"}, fault[2])
        if fault == "read_timeout":
            raise requests.ReadTimeout("synthetic timeout after commit")
        if fault == "reset":
            raise requests.ConnectionError(ProtocolError("connection reset"))
        if fault == "500":
            return _response(request, 500, {"error": "internal_server_error"})
        if fault == "unreadable":
            response = _response(request, status)
            response._content = b"<html>proxy</html>"
            return response
        if isinstance(body, dict) and status in (200, 201):
            body.update(self.response_patch)
        return _response(request, status, body)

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
            # calculate_signed_amount: income negative, expense positive.
            magnitude = Decimal(params["amount"]).copy_abs()
            signed = -magnitude if params.get("nature") == "income" else magnitude
            entry = {
                "id": str(uuid.uuid4()),
                "account_id": account,
                "name": params["name"],
                "date": params["date"],
                "currency": params.get("currency") or "USD",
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
            "date": entry["date"],
            "name": entry["name"],
            "currency": entry["currency"],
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

    def send(_adapter, request, **_options):
        return stub.send(request)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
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


def test_probe_does_not_follow_redirects(client, sure):
    sure.list_status = 308
    sure.list_headers = {"Location": "https://elsewhere.invalid/api/v1/transactions"}
    assert client.supports_idempotency() is False
    assert [r for r in sure.requests if r[0] != "sure.invalid"] == []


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


def test_create_then_matching_replay_is_existing(client, sure):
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


def test_income_is_matched_with_sures_sign_convention(client, sure):
    income = txn(nature="income")
    assert client.create_idempotent(income, EXTERNAL_ID).status == CREATED
    assert sure.keyed_entries()[0]["amount_decimal"] == "-43.2100"
    assert client.create_idempotent(income, EXTERNAL_ID).status == EXISTING


def test_same_external_id_in_another_account_is_a_separate_entry(client, sure):
    assert client.create_idempotent(txn(), EXTERNAL_ID).status == CREATED
    other = client.create_idempotent(txn(account=OTHER_ACCOUNT), EXTERNAL_ID)
    assert other.status == CREATED
    assert len(sure.keyed_entries()) == 2


MISMATCHES = {
    "account": {"account": {"id": OTHER_ACCOUNT, "name": "Other"}},
    "date": {"date": "2026-01-06"},
    "currency": {"currency": "EUR"},
    "amount": {"amount_decimal": "43.2200"},
    "amount_sign": {"amount_decimal": "-43.2100"},
}


@pytest.mark.parametrize("field", sorted(MISMATCHES))
def test_replay_200_with_a_mismatched_field_is_review(client, sure, field):
    first = client.create_idempotent(txn(), EXTERNAL_ID)
    assert first.status == CREATED
    sure.response_patch = MISMATCHES[field]
    replay = client.create_idempotent(txn(), EXTERNAL_ID)
    assert replay.status == REVIEW
    assert replay.code == SURE_REPLAY_MISMATCH
    assert replay.remote_id == first.remote_id
    assert not replay.is_successful and replay.needs_review
    assert replay.mismatched_fields == (field.removesuffix("_sign"),)


@pytest.mark.parametrize("field", sorted(MISMATCHES))
def test_delivery_201_with_a_mismatched_field_is_review(client, sure, field):
    sure.response_patch = MISMATCHES[field]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, attempts=3)
    assert result.state == "review:sure_replay_mismatch"
    assert result.needs_review and not result.delivered
    assert result.remote_id == sure.keyed_entries()[0]["id"]
    assert result.attempts == 1  # a review is never retried
    assert len(sure.posts) == 1


def test_entry_edited_in_sure_is_review_not_existing(client, sure):
    assert client.create_idempotent(txn(), EXTERNAL_ID).status == CREATED
    sure.keyed_entries()[0]["amount_decimal"] = "50.0000"
    result = client.deliver_with_retry(txn(), EXTERNAL_ID)
    assert result.state == delivery_review(SURE_REPLAY_MISMATCH)


def test_missing_evidence_is_review(client, sure):
    sure.response_patch = {"account": None, "date": None}
    result = client.create_idempotent(txn(), EXTERNAL_ID)
    assert result.status == REVIEW
    assert result.mismatched_fields == ("account", "date")


def test_currency_is_not_compared_when_none_was_sent(client, sure):
    result = client.create_idempotent(txn(currency=None), EXTERNAL_ID)
    assert result.status == CREATED


def test_echo_mismatch_is_review_and_revokes_the_probe(client, sure):
    sure.drop_on_create = True  # list exposes the keys, create ignores them
    result = client.create_idempotent(txn(), EXTERNAL_ID)
    assert result.status == REVIEW
    assert result.code == SURE_IDEMPOTENCY_UNSUPPORTED
    assert not result.is_successful
    assert result.remote_id  # so the stray entry can be found
    again = client.create_idempotent(txn(), EXTERNAL_ID)
    assert again.code == SURE_IDEMPOTENCY_NOT_CONFIRMED
    assert len(sure.posts) == 1


def test_echo_mismatch_is_not_retried(client, sure, fake_time):
    sure.drop_on_create = True
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, attempts=5)
    assert result.state == f"review:{SURE_IDEMPOTENCY_UNSUPPORTED}"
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


def test_create_idempotent_does_not_retry_and_reports_ambiguous(client, sure):
    sure.faults = ["read_timeout"]
    result = client.create_idempotent(txn(), EXTERNAL_ID)
    assert result.status == AMBIGUOUS
    assert result.code == "sure_api_error:timeout"
    assert not result.is_successful
    assert len(sure.posts) == 1


# -- terminal ambiguity: never a second POST ---------------------------------------


@pytest.mark.parametrize(
    "fault",
    [
        "read_timeout",
        "read_timeout_before",
        "reset",
        "500",
        ("status", 502, {}),
        ("status", 503, {"Retry-After": "1"}),
        ("status", 202, {}),
        ("status", 429, {}),
        ("status", 429, {"Retry-After": "7"}),
        "unreadable",
    ],
    ids=str,
)
def test_ambiguous_outcome_ends_delivery_after_one_post(client, sure, fake_time, fault):
    sure.faults = [fault]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, attempts=5)
    assert result.state == "ambiguous"
    assert not result.delivered
    assert result.attempts == 1
    assert len(sure.posts) == 1
    assert fake_time.sleeps == []


def test_post_429_is_ambiguous_and_never_reposted(client, sure, fake_time):
    # Conservative default: nothing proves a 429 came from before the write
    # (an intermediary may have forwarded it), so it is not retried.
    sure.faults = [("status", 429, {})]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, attempts=5)
    assert result.state == "ambiguous"
    assert result.attempts == 1
    assert result.retry_after_seconds is None
    assert len(sure.posts) == 1
    assert fake_time.sleeps == []

    sure.faults = [("status", 429, {})]
    single = client.create_idempotent(txn(), EXTERNAL_ID + "-x")
    assert single.status == AMBIGUOUS
    assert single.code == "sure_api_error:429"


def test_post_429_exposes_retry_after_seconds(client, sure, fake_time):
    sure.faults = [("status", 429, {"Retry-After": "7"})]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, attempts=5)
    assert result.state == "ambiguous"
    assert result.retry_after_seconds == 7
    assert len(sure.posts) == 1
    assert fake_time.sleeps == []


def test_post_429_exposes_retry_after_http_date(client, sure, fake_time):
    when = datetime.fromtimestamp(fake_time.now + 12, UTC)
    sure.faults = [("status", 429, {"Retry-After": format_datetime(when, True)})]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID)
    assert result.state == "ambiguous"
    assert result.retry_after_seconds == 12
    assert len(sure.posts) == 1


def test_post_429_past_http_date_is_zero(client, sure, fake_time):
    when = datetime.fromtimestamp(fake_time.now - 3600, UTC)
    sure.faults = [("status", 429, {"Retry-After": format_datetime(when, True)})]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID)
    assert result.state == "ambiguous"
    assert result.retry_after_seconds == 0


def test_post_429_huge_retry_after_is_infinite(client, sure):
    sure.faults = [("status", 429, {"Retry-After": "9" * 5000})]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID)
    assert result.state == "ambiguous"
    assert result.retry_after_seconds == float("inf")


@pytest.mark.parametrize(
    "header",
    ["-5", "1.5", "\u0663", "soon-ish", "", "   ", "+3", "1e3", "Fri, 99 Foo 2026"],
    ids=repr,
)
def test_post_429_malformed_retry_after_is_none(client, sure, fake_time, header):
    sure.faults = [("status", 429, {"Retry-After": header})]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID)
    assert result.state == "ambiguous"
    assert result.retry_after_seconds is None
    assert len(sure.posts) == 1


def test_429_after_a_connect_retry_is_ambiguous(client, sure, fake_time):
    sure.faults = ["connect_timeout", ("status", 429, {"Retry-After": "3"})]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, attempts=5, backoff=1)
    assert result.state == "ambiguous"
    assert result.attempts == 2
    assert result.retry_after_seconds == 3
    assert len(sure.posts) == 2
    assert fake_time.sleeps == [1]


def test_ambiguity_after_a_retried_attempt_is_still_ambiguous(client, sure, fake_time):
    sure.faults = ["connect_timeout", "read_timeout"]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, attempts=5)
    assert result.state == "ambiguous"
    assert result.attempts == 2
    assert len(sure.posts) == 2


@pytest.mark.parametrize("later", [401, 403, 404, 422])
def test_ambiguity_is_sticky_through_later_failures(later):
    ambiguous = CreationResult(False, False, status=AMBIGUOUS, code="sure_api_error")
    failed = CreationResult(False, False, status=FAILED, code=f"sure_api_error:{later}")
    review = CreationResult(
        False, False, status=REVIEW, code=SURE_REPLAY_MISMATCH, remote_id="x"
    )
    assert final_delivery_state([ambiguous, failed]) == "ambiguous"
    assert final_delivery_state([ambiguous, review]) == "ambiguous"
    assert final_delivery_state([failed]) == f"failed:sure_api_error:{later}"


def test_ambiguity_followed_by_401_sends_nothing_more(client, sure):
    sure.faults = ["read_timeout", ("status", 401, {})]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, attempts=3)
    assert result.state == "ambiguous"
    assert len(sure.posts) == 1


# -- retries that are safe: the request never reached the server -----------------


@pytest.mark.parametrize("fault", ["connect_timeout", "refused"])
def test_connect_failure_is_retried(client, sure, fake_time, fault):
    sure.faults = [fault, fault]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, attempts=3, backoff=1)
    assert result.state == "created"
    assert result.attempts == 3
    assert fake_time.sleeps == [1, 2]
    assert len(sure.keyed_entries()) == 1
    assert {p["transaction"]["external_id"] for p in sure.posts} == {EXTERNAL_ID}


def test_connect_failures_exhausted_are_a_definite_failure(client, sure):
    sure.faults = ["connect_timeout"] * 3
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, attempts=3)
    assert result.state == "failed:sure_api_error:connection"
    assert sure.keyed_entries() == []


def test_validation_error_is_not_retried(client, sure, fake_time):
    result = client.deliver_with_retry(
        txn(category_id="unknown"), EXTERNAL_ID, attempts=3
    )
    assert result.state == "failed:sure_api_error:422"
    assert result.attempts == 1
    assert len(sure.posts) == 1
    assert fake_time.sleeps == []


@pytest.mark.parametrize(
    "value", ["-5", "1.5", "\u0663", "junk", "", "9" * 100_000, None, 7]
)
def test_parse_retry_after_never_raises(value):
    parsed = _parse_retry_after(value, 0.0)
    assert parsed is None or parsed == float("inf")


def test_callable_backoff(client, sure, fake_time):
    sure.faults = ["refused", "connect_timeout"]
    result = client.deliver_with_retry(
        txn(), EXTERNAL_ID, attempts=3, backoff=lambda attempt: 0.5 * attempt
    )
    assert result.state == "created"
    assert fake_time.sleeps == [0.5, 1.0]


# -- redirects ---------------------------------------------------------------------


FOREIGN = {"Location": "https://elsewhere.invalid/api/v1/transactions"}


def _only_configured_origin(sure):
    assert {host for host, _method, _key in sure.requests} == {"sure.invalid"}
    assert all(key for _host, _method, key in sure.requests)


def test_303_after_processing_is_ambiguous_and_not_forwarded(client, sure, fake_time):
    # RFC 9110 15.4.4: the POST may be processed before a 303 See Other.
    sure.faults = [("after", 303, FOREIGN)]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, attempts=3)
    assert result.state == "ambiguous"
    assert result.attempts == 1
    assert len(sure.posts) == 1
    assert len(sure.keyed_entries()) == 1  # it was written
    assert fake_time.sleeps == []
    _only_configured_origin(sure)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_is_ambiguous_not_followed_or_retried(client, sure, fake_time, status):
    sure.faults = [("status", status, FOREIGN)]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, attempts=3)
    assert result.state == "ambiguous"
    assert result.attempts == 1
    assert len(sure.posts) == 1
    assert fake_time.sleeps == []
    _only_configured_origin(sure)


@pytest.mark.parametrize("status", [301, 307, 308])
def test_redirect_after_a_connect_retry_stays_ambiguous(client, sure, status):
    sure.faults = ["connect_timeout", ("status", status, FOREIGN)]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, attempts=5)
    assert result.state == "ambiguous"
    assert result.attempts == 2
    _only_configured_origin(sure)


# -- 4xx: failed only with Sure's own pre-write evidence -----------------------

SURE_NO_WRITE = {
    401: {"error": "unauthorized", "message": "Access token or API key is invalid"},
    403: {"error": "insufficient_scope", "message": "requires the 'write' scope"},
    422: {"error": "validation_failed", "message": "Unknown tag id"},
}


@pytest.mark.parametrize("status", sorted(SURE_NO_WRITE))
def test_sure_pre_write_error_is_failed(client, sure, fake_time, status):
    sure.faults = [("status", status, {}, SURE_NO_WRITE[status])]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, attempts=3)
    assert result.state == f"failed:sure_api_error:{status}"
    assert result.attempts == 1
    assert len(sure.posts) == 1


@pytest.mark.parametrize(
    "body",
    [
        "<html><body>Unauthorized</body></html>",
        {"message": "no error key"},
        {"error": "something_else"},
        ["validation_failed"],
    ],
    ids=["html", "no-error-key", "other-code", "not-an-object"],
)
@pytest.mark.parametrize("status", sorted(SURE_NO_WRITE))
def test_pre_write_status_without_sures_shape_is_ambiguous(client, sure, status, body):
    sure.faults = [("status", status, {}, body)]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, attempts=3)
    assert result.state == "ambiguous"
    assert len(sure.posts) == 1


def test_sure_shape_with_a_non_json_content_type_is_ambiguous(client, sure):
    sure.faults = [
        ("status", 422, {}, json.dumps({"error": "validation_failed"})),
    ]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID)
    assert result.state == "ambiguous"


@pytest.mark.parametrize("status", [400, 404, 405, 408, 409, 410, 413, 415, 418])
def test_other_4xx_is_ambiguous(client, sure, fake_time, status):
    sure.faults = [("status", status, {}, {"error": "bad_request"})]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, attempts=3)
    assert result.state == "ambiguous"
    assert result.attempts == 1
    assert len(sure.posts) == 1
    assert fake_time.sleeps == []


@pytest.mark.parametrize(
    "fault",
    [
        ("status", 401, {}, SURE_NO_WRITE[401]),
        ("status", 403, {}, SURE_NO_WRITE[403]),
        ("status", 422, {}, SURE_NO_WRITE[422]),
        ("status", 405, {}, {"error": "x"}),
        ("status", 409, {}, {"error": "x"}),
        ("status", 413, {}, "<html>too large</html>"),
        ("status", 303, FOREIGN),
    ],
    ids=["401", "403", "422", "405", "409", "413", "303"],
)
def test_ambiguity_is_sticky_before_each_outcome(client, sure, fault):
    # Once an attempt is ambiguous nothing more is posted, so a later
    # outcome cannot turn the delivery into a (retryable) failure.
    sure.faults = ["read_timeout", fault]
    result = client.deliver_with_retry(txn(), EXTERNAL_ID, attempts=3)
    assert result.state == "ambiguous"
    assert len(sure.posts) == 1
    assert sure.faults == [fault]  # never consumed


def test_stub_follows_redirects_when_allowed(sure):
    # Control: requests itself would follow, and would carry X-Api-Key along
    # (it strips only Authorization), which is why keyed writes disable it.
    sure.faults = [("status", 307, {"Location": "https://elsewhere.invalid/x"})]
    response = requests.post(
        f"{API_URL}/transactions",
        json={"transaction": {"account_id": ACCOUNT}},
        headers={"X-Api-Key": TEST_API_KEY},
        timeout=1,
    )
    assert response.status_code == 201
    assert ("elsewhere.invalid", "POST", True) in sure.requests


# -- concurrency and legacy path -------------------------------------------------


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
        SURE_REPLAY_MISMATCH,
    ):
        assert is_safe_error_code(code)
        assert sanitize_stored_error(code) == code
        assert is_safe_delivery_state(delivery_failed(code))
    for state in (
        "created",
        "existing",
        "ambiguous",
        "failed:sure_api_error:429",
        "review:sure_replay_mismatch",
        "review:sure_idempotency_unsupported",
    ):
        assert is_safe_delivery_state(state)
    for state in (
        "failed:",
        "failed:-",
        "failed:sure_idempotency_unsupported: free text",
        f"failed:{PAYEE}",
        "review",
        "review:",
        "review:sure_api_error:500",
        f"review:{PAYEE}",
        "created ",
        "pending",
        None,
    ):
        assert not is_safe_delivery_state(state)
    assert delivery_failed(f"oops {PAYEE}") == "failed:internal_error"
    assert delivery_review(f"oops {PAYEE}") == "review:sure_replay_mismatch"
    assert sanitize_stored_error("sure_idempotency_unsupported:x") == LEGACY_ERROR


SENSITIVE = (PAYEE, "Unique Payee", AMOUNT, ACCOUNT, EXTERNAL_ID, "sure.invalid")


def _run_every_path(client, sure):
    sure.faults = ["connect_timeout", "refused"]
    client.deliver_with_retry(txn(), EXTERNAL_ID, attempts=4)
    sure.faults = [("status", 429, {"Retry-After": "1"})]
    client.deliver_with_retry(txn(), EXTERNAL_ID + "-7")
    client.deliver_with_retry(txn(), EXTERNAL_ID)
    client.deliver_with_retry(txn(category_id="unknown"), EXTERNAL_ID + "-2")
    sure.faults = ["read_timeout"]
    client.deliver_with_retry(txn(), EXTERNAL_ID + "-3", attempts=2)
    sure.response_patch = {"amount_decimal": "99.0000"}
    client.deliver_with_retry(txn(), EXTERNAL_ID + "-6")
    sure.response_patch = {}
    sure.drop_on_create = True
    client.create_idempotent(txn(), EXTERNAL_ID + "-4")
    client.create_idempotent(txn(), EXTERNAL_ID + "-5")


def test_no_sensitive_values_on_stdout_or_stderr(client, sure, capfd):
    _run_every_path(client, sure)
    out, err = capfd.readouterr()
    assert "txn.deliver retry attempt=2 reason=connect" in out
    assert "txn.deliver retry attempt=3 reason=connect" in out
    assert "txn.deliver created attempt=3" in out
    assert "txn.deliver existing attempt=1" in out
    assert "txn.deliver failed code=sure_api_error:422" in out
    assert "txn.deliver ambiguous attempts=1" in out
    assert "txn.deliver mismatch code=sure_replay_mismatch fields=amount" in out
    assert "txn.deliver review code=sure_replay_mismatch attempts=1" in out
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


# -- bootstrap write into an empty family (#96) ---------------------------------


def test_empty_family_bootstraps_over_http_and_logs_fixed_words(client, sure, capfd):
    sure.entries.clear()
    assert client.supports_idempotency() is False
    assert sure.posts == []

    first = client.deliver_with_retry(txn(), EXTERNAL_ID)
    second = client.deliver_with_retry(txn(), "second-key")

    assert first.state == "created" and first.attempts == 1
    assert second.state == "created"
    assert client.supports_idempotency() is True
    out = capfd.readouterr().out
    assert "txn.probe idempotency=bootstrap reason=empty" in out
    assert "txn.probe idempotency=supported reason=ok after=bootstrap" in out
    assert PAYEE not in out and EXTERNAL_ID not in out


def test_empty_family_bootstrap_to_a_server_ignoring_keys_is_review(client, sure):
    sure.entries.clear()
    sure.drop_on_create = True

    first = client.deliver_with_retry(txn(), EXTERNAL_ID)
    later = client.deliver_with_retry(txn(), "second-key")

    assert first.state == "review:sure_idempotency_unsupported"
    assert later.state == "failed:sure_idempotency_unsupported:probe"
    assert len(sure.posts) == 1
