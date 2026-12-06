"""Offline characterization tests through the dashboard and worker entry points."""

from __future__ import annotations

import json
import runpy
import time
from contextlib import contextmanager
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
            transactions = self.delivered
            if "search" in query:
                transactions = [
                    item for item in transactions if item["name"] in query["search"]
                ]
            result = {
                "transactions": [
                    {**item, "amount": str(item["amount"])} for item in transactions
                ]
            }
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


@pytest.fixture
def ingest_setup(monkeypatch, tmp_path):
    consume = tmp_path / "incoming"
    consume.mkdir()
    data = tmp_path / "data"
    database_path = data / "sure-sync.db"
    database_url = f"sqlite:///{database_path}"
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
        (REMOTE_ACCOUNT, "2026-01-05", -12.34, "expense", "USD"),
        (REMOTE_ACCOUNT, "2026-01-06", 25.67, "income", "USD"),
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
