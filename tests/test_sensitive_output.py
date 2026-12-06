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
from worker.handlers import intake_readiness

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
    assert re.search(
        r"file\.processed file=ofx#[0-9a-f]{4}-[0-9a-f]{4} transactions=1 created=1 duplicates=0",
        out,
    )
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
    assert re.fullmatch(r"ofx#[0-9a-f]{4}-[0-9a-f]{4}", stats["last_file"])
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
    (consume / "empty.ofx").write_text(f"<OFX>{PAYEE} {AMOUNT} {ACCOUNT_NUMBER}</OFX>")

    start_worker()

    surfaces = _surfaces(capsys, data, client)
    _assert_absent(surfaces)
    assert (
        json.loads(surfaces["/api/stats"])["last_error"]
        == "unsupported_file: no transactions found"
    )


def test_unfinished_inbox_file_stays_private_and_never_reaches_sure(
    ingest, capsys, monkeypatch
):
    consume, data, sure, client = ingest
    source = consume / "Synthetic Customer Private Export.ofx"
    source.write_text(f"<OFX>{PAYEE} {AMOUNT} {ACCOUNT_NUMBER}")
    original = source.read_bytes()
    now = 0.0

    def sleep(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(intake_readiness, "sleep", sleep)
    monkeypatch.setattr(intake_readiness, "monotonic", lambda: now)
    start_worker()

    assert source.read_bytes() == original
    assert not sure.lookups and not sure.delivered
    assert not list((consume / "failed").rglob("*.ofx"))
    assert not list((consume / "processed").rglob("*.ofx"))
    surfaces = _surfaces(capsys, data, client)
    assert "intake.deferred" in surfaces["stdout"]
    assert source.name not in surfaces["stdout"]
    _assert_absent(surfaces)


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


_LABEL_IN_LOG_RE = re.compile(
    r"file=((?:ofx|qfx|qbo|csv|file)#[0-9a-f]{4}-[0-9a-f]{4})"
)


@pytest.mark.parametrize("outcome", ["success", "unmapped", "parse_error"])
def test_ordinary_file_name_never_reaches_default_output(ingest, capfd, outcome):
    """stdout/stderr, stats.json and /api/stats carry only the opaque label."""
    consume, data, sure, client = ingest
    if outcome != "unmapped":
        map_account(client)
    amount = f"-{AMOUNT}xyz" if outcome == "parse_error" else f"-{AMOUNT}"
    statement(consume / ORDINARY_NAME, ("p-1", 5, "DEBIT", amount, PAYEE))
    capfd.readouterr()

    start_worker()

    archived = list(
        (consume / ("processed" if outcome == "success" else "failed")).rglob("*")
    )
    archived_files = [p for p in archived if p.is_file()]
    assert len(archived_files) == 1
    archive_path = archived_files[0]
    captured = capfd.readouterr()
    stats_json = (data / "stats.json").read_text()
    api = client.get("/api/stats").text
    surfaces = {
        "stdout": captured.out,
        "stderr": captured.err,
        "stats.json": stats_json,
        "/api/stats": api,
    }
    forbidden = (
        SECRETS
        + ORDINARY_PARTS
        + (
            str(archive_path),
            str(archive_path.parent),
            archive_path.name,
        )
    )
    _assert_absent(surfaces, forbidden)

    stats_label = json.loads(api)["last_file"]
    assert re.fullmatch(r"ofx#[0-9a-f]{4}-[0-9a-f]{4}", stats_label)
    log_labels = set(_LABEL_IN_LOG_RE.findall(captured.out))
    assert log_labels == {stats_label}
    events = ["file.processing", "file.archived"]
    if outcome != "parse_error":
        events.append("file.parsed")
    for event in events:
        assert f"{event} file={stats_label}" in captured.out
    final = "file.processed" if outcome == "success" else "file.failed"
    assert f"{final} file={stats_label}" in captured.out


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
    assert re.fullmatch(r"ofx#[0-9a-f]{4}-[0-9a-f]{4}", stats["last_file"])
    assert stats["metrics"]["failed"] == (0 if mapped else 1)


@pytest.mark.parametrize(
    "old_file, old_error",
    [
        (ORDINARY_NAME, "parse_error: Alice paid 99.99"),
        ("statement_Alice_99.99.ofx", "unmapped_account: Alice Smith 99.99"),
        ("ofx#3f9a-2c1b Alice", "sure_api_error:500 Alice paid 99.99"),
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
        "archive_error",
        "archive_error:unavailable",
        "archive_error:not_removed",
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
        "archive_error: Archiving failed; the worker did not remove the input.",
        "Archive destination unavailable; no Sure writes attempted.",
        "archive_error:unavailable /srv/incoming/Alice.ofx",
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
    assert re.fullmatch(r"ofx#[0-9a-f]{4}-[0-9a-f]{4}", label)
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
        ("ofx#3f9a-2c1b", "ofx#3f9a-2c1b"),
        ("file#0000-0000", "file#0000-0000"),
        ("ofx#3F9A-2C1B", LEGACY_FILE),
        ("ofx#3f9a-2c1", LEGACY_FILE),
        ("ofx#3f9a-2c1b0", LEGACY_FILE),
        ("ofx#3f9a2c1b", LEGACY_FILE),
        ("ofx#123456-78", LEGACY_FILE),
        ("pdf#3f9a-2c1b", LEGACY_FILE),
        ("ofx#3f9a-2c1b Alice", LEGACY_FILE),
        ("ofx#3f9a-2c1b\n", LEGACY_FILE),
        (ORDINARY_NAME, LEGACY_FILE),
        ("statement_••••1234.ofx", LEGACY_FILE),
        ("incoming statement", LEGACY_FILE),
        ("legacy_file", LEGACY_FILE),
        (42, LEGACY_FILE),
    ],
)
def test_file_label_grammar(value, expected):
    assert sanitize_stored_file_label(value) == expected


@pytest.mark.parametrize("parse_fails", [False, True])
def test_archive_failure_logs_only_label_and_code(
    tmp_path, monkeypatch, capfd, parse_fails
):
    """#60 archive failures: default output has no file name, path or OS error."""
    from importlib import import_module
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import Mock

    from core.helpers import file
    from core.models.stats import AppStats

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "worker"))
    processor_module = import_module("processors.ofx_processor")
    monkeypatch.setattr(processor_module, "DATA_PATH", str(tmp_path))
    monkeypatch.setattr(processor_module, "FAILED_DIR", str(tmp_path / "failed"))
    monkeypatch.setattr(processor_module, "PROCESSED_DIR", str(tmp_path / "done"))

    source = tmp_path / ORDINARY_NAME
    source.write_text("synthetic")
    parser = Mock()
    if parse_fails:
        parser.parse.side_effect = ValueError(f"bad amount {AMOUNT} for {PAYEE}")
    else:
        parser.parse.return_value = [
            {"bank_id": "b-1", "account_id": "a-1", "date": None}
        ]
    mapping = SimpleNamespace(
        bank_name="Alice Smith Bank",
        account_name="Alice checking",
        sure_account_id="remote",
    )
    processor = processor_module.OFXProcessor(
        parser, Mock(), {"b-1:a-1": mapping}, AppStats()
    )

    def unavailable(*_args):
        raise PermissionError(f"denied: {tmp_path}/Alice Smith")

    monkeypatch.setattr(file.os, "link", unavailable)
    capfd.readouterr()

    processor.process(source)

    captured = capfd.readouterr()
    stats_json = (tmp_path / "stats.json").read_text()
    label = file_label(ORDINARY_NAME)
    code = "archive_error:not_removed" if parse_fails else "archive_error:unavailable"
    assert f"file.archive_failed file={label} error={code}" in captured.out
    stats = json.loads(stats_json)
    assert stats["last_file"] == label
    assert stats["last_error"] == code
    surfaces = {"stdout": captured.out, "stderr": captured.err, "stats": stats_json}
    _assert_absent(surfaces, ORDINARY_PARTS + (PAYEE, AMOUNT, str(tmp_path), "denied"))


def test_stats_write_failure_during_parse_failure_is_contained(
    tmp_path, monkeypatch, capfd
):
    """A failing stats.json write inside the failure handler must not escape.

    No traceback (which would chain the sensitive parse error), no path, and
    the input is still archived to the failed directory.
    """
    from importlib import import_module
    from pathlib import Path
    from unittest.mock import Mock

    from core.helpers import file
    from core.models.stats import AppStats

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "worker"))
    processor_module = import_module("processors.ofx_processor")
    monkeypatch.setattr(processor_module, "DATA_PATH", str(tmp_path))
    monkeypatch.setattr(processor_module, "FAILED_DIR", str(tmp_path / "failed"))
    monkeypatch.setattr(processor_module, "PROCESSED_DIR", str(tmp_path / "done"))

    source = tmp_path / ORDINARY_NAME
    source.write_text("synthetic")
    parser = Mock()
    parser.parse.side_effect = ValueError(f"bad amount {AMOUNT} for {PAYEE}")
    processor = processor_module.OFXProcessor(parser, Mock(), {}, AppStats())

    real_open = file.os.open

    def failing_open(path, *args, **kwargs):
        if str(path).endswith("stats.json"):
            raise PermissionError(f"denied: {path}")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(file.os, "open", failing_open)
    capfd.readouterr()

    processor.process(source)  # must not raise

    captured = capfd.readouterr()
    assert "stats.write_failed error=PermissionError" in captured.out
    assert "Traceback" not in captured.out + captured.err
    assert not source.exists()
    archived = list((tmp_path / "failed").rglob("*"))
    assert any(path.is_file() for path in archived)
    assert not (tmp_path / "stats.json").exists()
    surfaces = {"stdout": captured.out, "stderr": captured.err}
    _assert_absent(
        surfaces,
        ORDINARY_PARTS + (PAYEE, AMOUNT, str(tmp_path), "denied", "stats.json"),
    )


def test_stats_save_reports_failure_without_raising(tmp_path, capfd):
    from core.models.stats import AppStats

    blocker = tmp_path / "not-a-directory"
    blocker.write_text("")
    assert AppStats().save(str(blocker / "stats.json")) is False
    captured = capfd.readouterr()
    assert "stats.write_failed error=" in captured.out
    assert str(tmp_path) not in captured.out + captured.err
