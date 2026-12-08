"""Offline characterization tests through the dashboard and worker entry points."""

from __future__ import annotations

import json
import runpy
import sqlite3
import time
from contextlib import contextmanager
from decimal import Decimal
from importlib import import_module
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from fastapi.testclient import TestClient
from sqlalchemy import text

from core import config, db
from core.clients.api_client import ApiClient

ROOT = Path(__file__).resolve().parents[1]
API_URL = "https://sure.invalid/api/v1"
TEST_API_KEY = "synthetic-test-key"
REMOTE_ACCOUNT = "synthetic-sure-account"
MAPPING = {
    "sure_account_id": REMOTE_ACCOUNT,
    "bank_name": "Example Bank",
    "bank_id": "000000001",
    "account_id": "000000001234",
    "account_name": "Example Checking",
}


class StubSure:
    """Mock transport, not the application's API or reconciliation code."""

    def __init__(self):
        self.lookups = []
        self.delivered = []

    def send(self, request):
        url = urlsplit(request.url)
        assert url.netloc == "sure.invalid"
        assert request.headers["X-Api-Key"] == TEST_API_KEY
        if request.method == "GET" and url.path == "/api/v1/accounts":
            result = {"accounts": [{"id": REMOTE_ACCOUNT, "name": "Example Checking"}]}
        elif request.method == "GET" and url.path == "/api/v1/transactions":
            query = parse_qs(url.query)
            self.lookups.append(query)
            transactions = [self.as_sure_entry(item) for item in self.delivered]
            if "search" in query:
                transactions = [
                    item for item in transactions if item["name"] in query["search"]
                ]
            # Sure's own filters: type is strict on the entry sign, and the
            # amount bounds compare against the signed entry amount.
            if "type" in query:
                wanted = query["type"][0]
                transactions = [
                    item
                    for item in transactions
                    if (Decimal(item["amount_decimal"]) < 0) == (wanted == "income")
                    and not Decimal(item["amount_decimal"]).is_zero()
                ]
            for bound, keep in (
                ("min_amount", lambda value, limit: value >= limit),
                ("max_amount", lambda value, limit: value <= limit),
            ):
                if bound in query:
                    limit = Decimal(query[bound][0])
                    transactions = [
                        item
                        for item in transactions
                        if keep(Decimal(item["amount_decimal"]), limit)
                    ]
            result = {"transactions": transactions}
        elif request.method == "POST" and url.path == "/api/v1/transactions":
            payload = json.loads(request.body)
            assert set(payload) == {"transaction"}
            self.delivered.append(payload["transaction"])
            result = {"transaction": {"id": f"test-{len(self.delivered)}"}}
        else:
            pytest.fail(f"Unexpected Sure request: {request.method} {url.path}")
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(result).encode()
        return response

    @staticmethod
    def as_sure_entry(item):
        """Render a stored create payload the way Sure's API returns it.

        Sure signs the entry from ``nature`` (income negative, expense
        positive) and exposes the exact value as ``amount_decimal``.
        """
        magnitude = Decimal(str(item["amount"])).copy_abs()
        entry = magnitude.copy_negate() if item["nature"] == "income" else magnitude
        return {
            **item,
            "amount": str(item["amount"]),
            "amount_decimal": format(entry, "f"),
            "classification": item["nature"],
        }


@pytest.fixture
def ingest_setup(request, monkeypatch, tmp_path):
    consume = tmp_path / "incoming"
    consume.mkdir()
    data = tmp_path / "data"
    database_path = data / "sure-sync.db"
    database_url = f"sqlite:///{database_path}"
    if getattr(request, "param", None) == "legacy-database":
        # A pre-Alembic SQLite database with a REAL amount column; startup
        # must migrate it before the worker writes exact text amounts.
        data.mkdir()
        fixture = ROOT / "tests" / "fixtures" / "database_legacy.sql"
        legacy = sqlite3.connect(database_path)
        with legacy:
            legacy.executescript(fixture.read_text(encoding="utf-8"))
        legacy.close()
    monkeypatch.setenv("DATABASE_URL", database_url)
    settings = {
        "API_KEY": TEST_API_KEY,
        "API_URL": API_URL,
        "CONSUME_PATH": str(consume),
        "DATA_PATH": str(data),
        "FAILED_DIR": str(consume / "failed"),
        "PROCESSED_DIR": str(consume / "processed"),
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
        monkeypatch.setattr(config, name, value)
    monkeypatch.chdir(ROOT)
    monkeypatch.syspath_prepend(str(ROOT / "worker"))
    processor = import_module("processors.ofx_processor")
    for name in ("DATA_PATH", "FAILED_DIR", "PROCESSED_DIR"):
        monkeypatch.setattr(processor, name, settings[name])

    sure = StubSure()

    def send(_session, request, **_options):
        return sure.send(request)

    monkeypatch.setattr(requests.sessions.Session, "send", send)

    # Exercise startup, the initial inbox scan, and graceful teardown without
    # waiting for a real watcher or introducing a race with a polling thread.
    started = False

    class OneShotObserver:
        def schedule(self, _handler, directory, *, recursive):
            assert directory == str(consume)
            assert not recursive

        def start(self):
            nonlocal started
            started = True

        def stop(self):
            nonlocal started
            started = False

        def join(self):
            assert not started

    def sleep(_seconds):
        if started:
            raise KeyboardInterrupt

    monkeypatch.setattr("watchdog.observers.polling.PollingObserver", OneShotObserver)
    monkeypatch.setattr(time, "sleep", sleep)
    # Keep the independent statement-stability clock out of the loop stub.
    readiness = import_module("worker.handlers.intake_readiness")
    monkeypatch.setattr(readiness, "sleep", lambda _seconds: None)

    @contextmanager
    def dashboard():
        web = import_module("web.app")
        monkeypatch.setattr(web, "api_client", ApiClient(API_URL, TEST_API_KEY))
        with TestClient(web.app) as client:
            yield client

    try:
        yield consume, data, sure, dashboard
    finally:
        db.get_engine().dispose()


@pytest.fixture
def ingest(ingest_setup):
    consume, data, sure, dashboard = ingest_setup
    with dashboard() as client:
        yield consume, data, sure, client


def statement(path, *entries):
    """Write a tiny synthetic OFX 1.x bank statement with no live identifiers."""
    transactions = "\n".join(
        "<STMTTRN>\n"
        f"<TRNTYPE>{kind}\n<DTPOSTED>2026010{day}\n<TRNAMT>{amount}\n"
        f"<FITID>{fitid}\n<NAME>{name}\n<MEMO>{name}\n</STMTTRN>"
        for fitid, day, kind, amount, name in entries
    )
    path.write_text(
        "OFXHEADER:100\nDATA:OFXSGML\nVERSION:102\nSECURITY:NONE\n"
        "ENCODING:USASCII\nCHARSET:1252\nCOMPRESSION:NONE\n"
        "OLDFILEUID:NONE\nNEWFILEUID:NONE\n\n"
        "<OFX><BANKMSGSRSV1><STMTTRNRS><STMTRS>\n"
        "<CURDEF>USD\n<BANKACCTFROM>\n<BANKID>000000001\n"
        "<ACCTID>000000001234\n<ACCTTYPE>CHECKING\n</BANKACCTFROM>\n"
        "<BANKTRANLIST>\n<DTSTART>20260101\n<DTEND>20260109\n"
        f"{transactions}\n</BANKTRANLIST>\n"
        "</STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>\n",
        encoding="ascii",
    )


def map_account(client):
    response = client.post("/api/accounts", json=MAPPING)
    assert response.status_code == 200
    assert response.json()["success"]
    mappings = client.get("/api/accounts").json()
    assert len(mappings) == 1
    assert mappings[0]["sure_account_id"] == REMOTE_ACCOUNT
    return mappings[0]["id"]


def start_worker():
    runpy.run_path(str(ROOT / "worker" / "main.py"), run_name="__main__")


def metrics(data):
    return json.loads((data / "stats.json").read_text())["metrics"]


def test_fresh_worker_initializes_database_before_dashboard(ingest_setup):
    _, data, sure, dashboard = ingest_setup
    assert not data.exists()

    start_worker()

    assert (data / "sure-sync.db").is_file()
    assert metrics(data) == {"processed": 0, "success": 0, "failed": 0}
    assert sure.delivered == []
    with db.get_engine().connect() as connection:
        assert connection.scalar(text("SELECT version_num FROM alembic_version"))
        assert connection.scalar(text("SELECT count(*) FROM account")) == 0

    with dashboard() as client:
        assert map_account(client) is not None


def test_worker_ingests_mapped_ofx_and_dashboard_can_read_it(ingest):
    consume, data, sure, client = ingest
    mapping_id = map_account(client)
    source = consume / "statement.OFX"
    statement(
        source,
        ("purchase-1", 5, "DEBIT", "-12.34", "Example Cafe"),
        ("pay-1", 6, "CREDIT", "25.67", "Example Pay"),
    )

    start_worker()

    assert not source.exists()
    assert len(list((consume / "processed").rglob("*.OFX"))) == 1
    assert metrics(data) == {"processed": 1, "success": 1, "failed": 0}
    assert sure.lookups[0]["account_ids[]"] == [REMOTE_ACCOUNT]
    assert sure.lookups[0]["start_date"] == ["2026-01-05"]
    assert sure.lookups[0]["end_date"] == ["2026-01-06"]
    assert [
        (
            tx["account_id"],
            tx["date"],
            tx["amount"],
            tx["nature"],
            tx["currency"].upper(),
        )
        for tx in sure.delivered
    ] == [
        # #3: exact fixed-point strings; direction comes from TRNAMT's sign
        # via `nature`, and Sure applies the sign itself.
        (REMOTE_ACCOUNT, "2026-01-05", "12.34", "expense", "USD"),
        (REMOTE_ACCOUNT, "2026-01-06", "25.67", "income", "USD"),
    ]
    rows = client.get("/api/transactions").json()
    assert len(rows) == 2
    assert all(tx["account_id"] == mapping_id and tx["is_successful"] for tx in rows)
    assert client.get("/api/accounts-sync").json()[0]["account_id"] == mapping_id
    home = client.get("/")
    assert home.status_code == 200
    assert "Example Checking" in home.text


def test_worker_archives_unmapped_ofx_without_sending_transactions(ingest):
    consume, data, sure, client = ingest
    source = consume / "unmapped.ofx"
    statement(source, ("purchase-1", 5, "DEBIT", "-12.34", "Example Cafe"))

    start_worker()

    assert not source.exists()
    assert len(list((consume / "failed").rglob("*.ofx"))) == 1
    assert metrics(data) == {"processed": 1, "success": 0, "failed": 1}
    assert "not mapped" in json.loads((data / "stats.json").read_text())["last_error"]
    assert sure.delivered == []
    assert client.get("/api/transactions").json() == []


class IdenticalPurchaseDropped(AssertionError):
    """Only mask the specific known duplicate failure, never setup/API errors."""


@pytest.mark.xfail(
    strict=True,
    raises=IdenticalPurchaseDropped,
    reason="Issue #6: existence-based delivery skips distinct identical purchases",
)
def test_two_identical_purchases_with_distinct_fitids_are_delivered(ingest):
    consume, data, sure, client = ingest
    map_account(client)
    statement(
        consume / "purchases.ofx",
        ("purchase-1", 5, "DEBIT", "-5.00", "Example Cafe"),
        ("purchase-2", 5, "DEBIT", "-5.00", "Example Cafe"),
    )

    start_worker()

    assert metrics(data) == {"processed": 1, "success": 1, "failed": 0}
    rows = client.get("/api/transactions").json()
    assert len(rows) == 2
    if len(sure.delivered) == 1 and sum(tx["is_duplicate"] for tx in rows) == 1:
        raise IdenticalPurchaseDropped("Sure received only one of the two purchases")
    assert len(sure.delivered) == 2
    assert not any(tx["is_duplicate"] for tx in rows)


@pytest.mark.parametrize("ingest_setup", ["legacy-database"], indirect=True)
def test_worker_on_migrated_legacy_database_stores_exact_amounts(ingest):
    consume, data, sure, client = ingest
    # The legacy fixture already holds one (stale) mapping, id 5.
    assert client.post("/api/accounts", json=MAPPING).json()["success"]
    (mapping_id,) = [
        item["id"]
        for item in client.get("/api/accounts").json()
        if item["sure_account_id"] == REMOTE_ACCOUNT
    ]
    statement(
        consume / "statement.ofx",
        ("purchase-1", 5, "DEBIT", "-1234567.89", "Example Cafe"),
        ("pay-1", 6, "CREDIT", "0.10", "Example Pay"),
    )

    start_worker()

    assert metrics(data) == {"processed": 1, "success": 1, "failed": 0}
    # The delivered JSON carries exact fixed-point strings, never floats.
    assert [(tx["amount"], tx["nature"]) for tx in sure.delivered] == [
        ("1234567.89", "expense"),
        ("0.10", "income"),
    ]
    rows = client.get("/api/transactions").json()
    # The legacy REAL row (12.34) was migrated to text; new rows keep the
    # exact OFX text, trailing zero included.
    assert [(tx["account_id"], tx["amount"]) for tx in rows] == [
        (5, "12.34"),
        (mapping_id, "1234567.89"),
        (mapping_id, "0.10"),
    ]


def test_reimport_after_legacy_wrong_sign_post_needs_review(ingest):
    consume, data, sure, client = ingest
    mapping_id = map_account(client)
    # What releases before #3 sent for a DEP of +25.67: the direction came
    # from TRNTYPE ("dep" is not "credit"), so Sure stored it as an expense.
    sure.delivered.append(
        {
            "account_id": REMOTE_ACCOUNT,
            "date": "2026-01-06",
            "amount": 25.67,
            "name": "Example Pay",
            "description": "Example Pay",
            "nature": "expense",
            "currency": "USD",
        }
    )
    statement(
        consume / "statement.ofx",
        ("purchase-1", 5, "DEBIT", "-12.34", "Example Cafe"),
        ("pay-1", 6, "DEP", "25.67", "Example Pay"),
    )

    start_worker()

    # Only the purchase is posted; the old row is neither duplicated with
    # the corrected sign nor modified.
    assert len(sure.delivered) == 2
    assert (sure.delivered[0]["amount"], sure.delivered[0]["nature"]) == (
        25.67,
        "expense",
    )
    assert (sure.delivered[1]["amount"], sure.delivered[1]["nature"]) == (
        "12.34",
        "expense",
    )
    assert metrics(data) == {"processed": 1, "success": 1, "failed": 0}
    rows = {tx["description"]: tx for tx in client.get("/api/transactions").json()}
    assert rows["Example Cafe"]["is_successful"]
    review = rows["Example Pay"]
    assert review["account_id"] == mapping_id
    assert (review["amount"], review["nature"]) == ("25.67", "income")
    assert not review["is_successful"] and not review["is_duplicate"]
    assert review["message"] == "review needed: legacy opposite-sign candidate"


@pytest.mark.xfail(
    strict=True,
    raises=IdenticalPurchaseDropped,
    reason="Issue #6: overlapping files underdeliver identical occurrences",
)
def test_identical_purchase_counts_across_overlapping_exports(ingest):
    consume, data, sure, client = ingest
    map_account(client)
    sent_by_export = []
    for export, count in enumerate((2, 2, 3), start=1):
        source = consume / f"export-{export}.ofx"
        statement(
            source,
            *(
                (f"purchase-{n}", 5, "DEBIT", "-5.00", "Example Cafe")
                for n in range(1, count + 1)
            ),
        )
        original = source.read_bytes()
        before = len(sure.delivered)
        start_worker()
        sent_by_export.append(len(sure.delivered) - before)
        assert not source.exists()
        # Check this import was archived. Preserving same-date archive
        # entries across imports is a separate requirement (#16).
        assert any(
            saved.read_bytes() == original
            for saved in (consume / "processed").rglob("*.ofx")
        )
        assert metrics(data) == {"processed": export, "success": export, "failed": 0}

    if sent_by_export == [1, 0, 0]:
        raise IdenticalPurchaseDropped("Sure received one of three distinct purchases")
    assert sent_by_export == [2, 0, 1]


@pytest.mark.parametrize(
    "bank_id",
    [
        "000\u200b000001",
        "000000001\ufeff",
        "000\x00000001",
        "000\u00a0000001",
        "000 000001",
    ],
)
def test_account_form_api_rejects_invisible_bank_id_on_create_and_edit(ingest, bank_id):
    _, _, _, client = ingest
    invalid = {**MAPPING, "bank_id": bank_id}
    created = client.post("/api/accounts", json=invalid)
    assert created.status_code == 422
    assert created.json() == {
        "detail": "Bank ID cannot contain spaces or invisible characters."
    }
    assert client.get("/api/accounts").json() == []
    account_id = map_account(client)
    updated = client.put(f"/api/accounts/{account_id}", json=invalid)
    assert updated.status_code == 422
    assert updated.json() == created.json()
    assert (
        client.get(f"/api/accounts/{account_id}").json()["bank_id"]
        == MAPPING["bank_id"]
    )


def test_account_form_allows_blank_bank_id_and_keeps_leading_zeros(ingest):
    _, _, _, client = ingest
    response = client.post("/api/accounts", json={**MAPPING, "bank_id": ""})
    assert response.json()["success"]
    saved = client.get("/api/accounts").json()[0]
    assert saved["bank_id"] == ""
    updated = client.put(f"/api/accounts/{saved['id']}", json=MAPPING)
    assert updated.json()["success"]
    assert client.get(f"/api/accounts/{saved['id']}").json()["bank_id"] == "000000001"
