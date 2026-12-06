"""What actually reaches stdout, stats.json and /api/stats (issue #15).

Drives the real worker and dashboard entry points through the offline harness
from ``test_ingest_regressions`` with a synthetic payee, amount and long
account number, and checks they only appear when ``LOG_SENSITIVE=true``.
"""

from __future__ import annotations

import json
import os

import pytest
import requests
import test_ingest_regressions as regressions
from test_ingest_regressions import (
    MAPPING,
    REMOTE_ACCOUNT,
    map_account,
    start_worker,
    statement,
)

from core.helpers.file import archive_file, safe_path_component

# Re-export the worker/dashboard harness fixture from the regression suite.
ingest = regressions.ingest

PAYEE = "Example Cafe Unique Payee"
AMOUNT = "12.34"
# Synthetic bank/account numbers written into the OFX by ``statement()``.
ACCOUNT_NUMBER = MAPPING["account_id"]
BANK_NUMBER = MAPPING["bank_id"]
SECRETS = (PAYEE, "Unique Payee", AMOUNT, ACCOUNT_NUMBER, BANK_NUMBER)


@pytest.fixture(autouse=True)
def _default_logging(monkeypatch):
    monkeypatch.delenv("LOG_SENSITIVE", raising=False)


def _surfaces(capsys, data, client):
    """Everything a user/operator sees by default: logs, stats.json, /api/stats."""
    out = capsys.readouterr().out
    stats_file = (data / "stats.json").read_text()
    response = client.get("/api/stats")
    assert response.status_code == 200
    return {"stdout": out, "stats.json": stats_file, "/api/stats": response.text}


def _assert_absent(surfaces, values=SECRETS):
    for where, text in surfaces.items():
        for value in values:
            assert value not in text, f"{value!r} leaked into {where}"


def _purchase(consume, name="statement.ofx"):
    statement(consume / name, ("purchase-1", 5, "DEBIT", f"-{AMOUNT}", PAYEE))


def test_successful_import_logs_only_event_codes_by_default(ingest, capsys):
    consume, data, sure, client = ingest
    map_account(client)
    _purchase(consume)

    start_worker()

    assert len(sure.delivered) == 1
    surfaces = _surfaces(capsys, data, client)
    _assert_absent(surfaces)
    out = surfaces["stdout"]
    assert "txn.create ok" in out
    assert "file.processed transactions=1 created=1 duplicates=0" in out
    # Sure account ids are masked too.
    assert REMOTE_ACCOUNT not in out
    stats = json.loads(surfaces["/api/stats"])
    assert stats["metrics"] == {"processed": 1, "success": 1, "failed": 0}
    assert stats["last_error"] == "-"


def test_duplicate_logs_only_event_code_by_default(ingest, capsys):
    consume, data, sure, client = ingest
    map_account(client)
    _purchase(consume, "first.ofx")
    start_worker()
    _purchase(consume, "second.ofx")
    capsys.readouterr()

    start_worker()

    assert len(sure.delivered) == 1
    surfaces = _surfaces(capsys, data, client)
    _assert_absent(surfaces)
    assert "txn.duplicate" in surfaces["stdout"]
    assert "duplicates=1" in surfaces["stdout"]


def test_sensitive_logging_opt_in_shows_transaction_details(
    ingest, capsys, monkeypatch
):
    consume, data, sure, client = ingest
    monkeypatch.setenv("LOG_SENSITIVE", "true")
    map_account(client)
    _purchase(consume)

    start_worker()

    surfaces = _surfaces(capsys, data, client)
    out = surfaces["stdout"]
    assert "[SENSITIVE]" in out
    assert PAYEE in out
    assert AMOUNT in out
    assert "Transaction created:" in out
    # Account numbers stay masked even in sensitive logs, and stats are
    # unaffected by LOG_SENSITIVE.
    assert ACCOUNT_NUMBER not in out
    _assert_absent({k: v for k, v in surfaces.items() if k != "stdout"})


def test_unmapped_account_failure_stores_category_only(ingest, capsys):
    consume, data, sure, client = ingest
    _purchase(consume, f"statement_{ACCOUNT_NUMBER}.ofx")

    start_worker()

    assert sure.delivered == []
    surfaces = _surfaces(capsys, data, client)
    _assert_absent(surfaces)
    stats = json.loads(surfaces["/api/stats"])
    assert stats["last_error"].startswith("unmapped_account")
    assert stats["last_file"].endswith("1234.ofx")
    assert "error=unmapped_account" in surfaces["stdout"]


def _fail_lookups(monkeypatch, sure, status=500):
    original = sure.send

    def send(request):
        if (
            request.method == "GET"
            and "/transactions" in request.url
            and "search=" in request.url
        ):
            response = requests.Response()
            response.status_code = status
            response.reason = "Server Error"
            response.url = request.url
            return response
        return original(request)

    monkeypatch.setattr(sure, "send", send)


@pytest.mark.parametrize("sensitive", [False, True])
def test_sure_api_error_keeps_url_query_out_of_stats(
    ingest, capsys, monkeypatch, sensitive
):
    consume, data, sure, client = ingest
    if sensitive:
        monkeypatch.setenv("LOG_SENSITIVE", "true")
    map_account(client)
    _fail_lookups(monkeypatch, sure)
    _purchase(consume)

    start_worker()

    surfaces = _surfaces(capsys, data, client)
    stats = json.loads(surfaces["/api/stats"])
    assert stats["last_error"] == "sure_api_error:500"
    assert stats["metrics"]["failed"] == 1
    # The HTTPError text embeds ?search=<payee>&min_amount=<amount>; the
    # query string is stripped even from sensitive logs.
    _assert_absent(surfaces)
    assert "error=sure_api_error:500" in surfaces["stdout"]
    assert ("HTTPError" in surfaces["stdout"]) is sensitive


@pytest.mark.parametrize("sensitive", [False, True])
def test_unparseable_file_is_a_parse_error(ingest, capsys, monkeypatch, sensitive):
    consume, data, sure, client = ingest
    if sensitive:
        monkeypatch.setenv("LOG_SENSITIVE", "true")
    # ofxparse's error message quotes the bad amount verbatim.
    statement(consume / "broken.ofx", ("p-1", 5, "DEBIT", f"-{AMOUNT}xyz", PAYEE))

    start_worker()

    surfaces = _surfaces(capsys, data, client)
    assert json.loads(surfaces["/api/stats"])["last_error"] == "parse_error"
    assert "error=parse_error" in surfaces["stdout"]
    # The exception detail only appears in the opt-in sensitive log line.
    detail = f"Invalid Transaction Amount: '-{AMOUNT}xyz"
    assert (detail in surfaces["stdout"]) is sensitive
    if sensitive:
        surfaces.pop("stdout")
    _assert_absent(surfaces)


def test_empty_statement_is_unsupported_file(ingest, capsys):
    consume, data, sure, client = ingest
    (consume / "empty.ofx").write_text(f"<OFX>{PAYEE} {AMOUNT} {ACCOUNT_NUMBER}")

    start_worker()

    surfaces = _surfaces(capsys, data, client)
    _assert_absent(surfaces)
    assert (
        json.loads(surfaces["/api/stats"])["last_error"]
        == "unsupported_file: no transactions found"
    )


def test_archive_path_components_from_api_cannot_escape(ingest, capsys):
    consume, data, sure, client = ingest
    response = client.post(
        "/api/accounts",
        json={**MAPPING, "bank_name": "../../../escaped", "account_name": ".."},
    )
    assert response.json()["success"]
    _purchase(consume)

    start_worker()

    archived = list((consume / "processed").rglob("*.ofx"))
    assert len(archived) == 1
    assert archived[0].relative_to(consume / "processed").parts[:2] == (
        ".._.._.._escaped",
        "unknown",
    )
    assert not list(consume.parent.rglob("escaped"))


@pytest.mark.parametrize(
    "value, expected",
    [
        (None, "unknown"),
        ("", "unknown"),
        ("  ", "unknown"),
        (".", "unknown"),
        ("..", "unknown"),
        ("../etc", ".._etc"),
        ("a/b\\c", "a_b_c"),
        ("nul\x00byte", "nul_byte"),
        ("line\nbreak", "linebreak"),
        ("Example Bank", "Example Bank"),
    ],
)
def test_safe_path_component(value, expected):
    assert safe_path_component(value) == expected


def test_archive_file_stays_in_base_dir(tmp_path):
    base = tmp_path / "failed"
    path = archive_file(str(base), "../../x", "/etc", "../../evil.ofx")
    assert os.path.commonpath([str(base), path]) == str(base)
    assert os.path.dirname(path).startswith(str(base / ".._.._x" / "_etc"))
    assert "/" not in os.path.basename(path)
