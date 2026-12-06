"""What actually reaches stdout, stats.json and /api/stats (issue #15).

Drives the real worker and dashboard entry points through the offline harness
from ``test_ingest_regressions`` with a synthetic payee, amount and long
account number, and checks they only appear when ``LOG_SENSITIVE=true``.
"""

from __future__ import annotations

import json
import os
import re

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

from core.helpers.errors import (
    LEGACY_ERROR,
    UnmappedAccountError,
    classify_error,
    is_safe_error_code,
    sanitize_stored_error,
)
from core.helpers.file import archive_file, safe_path_component
from core.models.stats import (
    LEGACY_FILE,
    file_label,
    sanitize_stored_file_label,
)

# Re-export the worker/dashboard harness fixtures from the regression suite
# (``ingest`` depends on ``ingest_setup``).
ingest_setup = regressions.ingest_setup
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
    assert re.fullmatch(r"ofx#[0-9a-f]{8}", stats["last_file"])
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


ORDINARY_NAME = "Alice Smith checking 2024-03 1234.56.ofx"
# The account's last 4 digits are shown masked by design, so only the
# file name's own name parts, date and amount are checked.
ORDINARY_PARTS = ("Alice", "Smith", "checking", "2024-03", "1234.56")


@pytest.mark.parametrize("mapped", [True, False])
def test_ordinary_file_name_never_reaches_stats(ingest, capsys, mapped):
    consume, data, sure, client = ingest
    if mapped:
        map_account(client)
    _purchase(consume, ORDINARY_NAME)

    start_worker()

    surfaces = _surfaces(capsys, data, client)
    surfaces.pop("stdout")
    _assert_absent(surfaces, SECRETS + ORDINARY_PARTS)
    stats = json.loads(surfaces["/api/stats"])
    assert re.fullmatch(r"ofx#[0-9a-f]{8}", stats["last_file"])
    assert stats["metrics"]["failed"] == (0 if mapped else 1)


@pytest.mark.parametrize(
    "old_file, old_error",
    [
        (ORDINARY_NAME, "parse_error: Alice paid 99.99"),
        ("statement_Alice_99.99.ofx", "unmapped_account: Alice Smith 99.99"),
        ("ofx#3f9a2c1b Alice", "sure_api_error:500 Alice paid 99.99"),
        ("Alice.ofx", "unsupported_file: Alice paid 99.99"),
        ("Alice", "parse_errorAlice 99.99"),
    ],
)
def test_old_stats_records_load_as_legacy(ingest, old_file, old_error):
    consume, data, sure, client = ingest
    (data / "stats.json").write_text(
        json.dumps({"last_file": old_file, "last_error": old_error})
    )

    response = client.get("/api/stats")

    assert response.status_code == 200
    stats = response.json()
    assert stats["last_file"] == "legacy_file"
    assert stats["last_error"] == "legacy_error"
    for value in ("Alice", "Smith", "99.99"):
        assert value not in response.text


def test_old_stats_record_is_rewritten_safely(ingest, capsys):
    consume, data, sure, client = ingest
    (data / "stats.json").write_text(
        json.dumps(
            {"last_file": ORDINARY_NAME, "last_error": "parse_error: Alice paid 99.99"}
        )
    )
    map_account(client)
    _purchase(consume)

    start_worker()

    surfaces = _surfaces(capsys, data, client)
    _assert_absent(surfaces, ("Alice", "99.99"))
    assert json.loads(surfaces["stats.json"])["last_error"] == "-"


@pytest.mark.parametrize(
    "code",
    [
        "-",
        "unsupported_file",
        "unsupported_file: no transactions found",
        "unmapped_account",
        "unmapped_account: account ••••0001:••••1234 is not mapped",
        "unmapped_account: account ••••:••••AB12 is not mapped",
        "unmapped_account: account ••••1234 is not mapped",
        "parse_error",
        "internal_error",
        "legacy_error",
        "sure_api_error",
        "sure_api_error:500",
        "sure_api_error:404",
        "sure_api_error:timeout",
        "sure_api_error:connection",
    ],
)
def test_error_grammar_accepts_safe_codes(code):
    assert is_safe_error_code(code)
    assert sanitize_stored_error(code) == code


@pytest.mark.parametrize(
    "code",
    [
        "parse_error: Alice paid 99.99",
        "parse_error:",
        "parse_error ",
        " parse_error",
        "PARSE_ERROR",
        "internal_error: details",
        "unsupported_file: Alice paid 99.99",
        "unsupported_file: no transactions found for Alice",
        "unmapped_account: Alice Smith 99.99",
        "unmapped_account: account 000000001234 is not mapped",
        "unmapped_account: account ••••12345 is not mapped",
        "unmapped_account: account ••••1234:••••99.9 is not mapped",
        "unmapped_account: account ••••0001:••••1234 is not mapped Alice",
        "sure_api_error:5000",
        "sure_api_error:50",
        "sure_api_error: 500",
        "sure_api_error:500 Alice",
        "sure_api_error:timeout?search=Alice",
        "sure_api_error:dns",
        "legacy_error: Alice",
        "parse_error\nAlice",
        "parse_error\n",
        "something else",
        123,
    ],
)
def test_error_grammar_rejects_free_text(code):
    assert not is_safe_error_code(code)
    assert sanitize_stored_error(code) == LEGACY_ERROR


def test_classify_error_drops_unsafe_safe_messages():
    assert classify_error(UnmappedAccountError("Alice 99.99")) == "unmapped_account"
    ok = UnmappedAccountError("account ••••0001:••••1234 is not mapped")
    assert classify_error(ok) == (
        "unmapped_account: account ••••0001:••••1234 is not mapped"
    )


def test_file_label_is_opaque_and_stable_within_run():
    label = file_label(ORDINARY_NAME)
    assert re.fullmatch(r"ofx#[0-9a-f]{8}", label)
    assert file_label(ORDINARY_NAME) == label
    assert file_label("Bob.ofx") != label
    assert file_label("Alice 99.99.QFX").startswith("qfx#")
    assert file_label("Alice 99.99.pdf").startswith("file#")
    assert file_label("Alice 99.99").startswith("file#")
    assert file_label(None) == "-"


@pytest.mark.parametrize(
    "value, expected",
    [
        (None, "-"),
        ("-", "-"),
        ("ofx#3f9a2c1b", "ofx#3f9a2c1b"),
        ("file#00000000", "file#00000000"),
        ("ofx#3F9A2C1B", LEGACY_FILE),
        ("ofx#3f9a2c1", LEGACY_FILE),
        ("ofx#3f9a2c1b0", LEGACY_FILE),
        ("pdf#3f9a2c1b", LEGACY_FILE),
        ("ofx#3f9a2c1b Alice", LEGACY_FILE),
        ("ofx#3f9a2c1b\n", LEGACY_FILE),
        (ORDINARY_NAME, LEGACY_FILE),
        ("statement_••••1234.ofx", LEGACY_FILE),
        ("legacy_file", LEGACY_FILE),
        (42, LEGACY_FILE),
    ],
)
def test_file_label_grammar(value, expected):
    assert sanitize_stored_file_label(value) == expected
