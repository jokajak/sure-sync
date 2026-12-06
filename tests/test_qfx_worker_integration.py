"""Run the real worker against a synthetic Sure HTTP transport."""

import re
import stat
from pathlib import Path

import pytest
from test_ingest_regressions import (
    MAPPING,
    REMOTE_ACCOUNT,
    metrics,
    start_worker,
)
from test_ingest_regressions import ingest_setup as ingest_setup

FIXTURES = Path(__file__).parent / "fixtures" / "qfx"


@pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")
@pytest.mark.parametrize(
    (
        "fixture",
        "filename",
        "bank_id",
        "account_id",
        "date",
        "currency",
        "amount",
        "nature",
    ),
    [
        (
            "legacy-bank.qfx",
            "Synthetic Bank Owner 2026-03 27.65.QFX",
            "123456780",
            "000001234",
            "2026-03-15",
            "USD",
            "27.65",
            "income",
        ),
        (
            "xml-card.qfx",
            "Synthetic Card Owner 2026-03 12.3400.qfx",
            "",
            "000004321",
            "2026-03-17",
            "CAD",
            "12.3400",
            "expense",
        ),
    ],
)
def test_worker_delivers_and_archives_qfx(
    ingest_setup,
    capsys,
    fixture,
    filename,
    bank_id,
    account_id,
    date,
    currency,
    amount,
    nature,
):
    consume, data, sure, dashboard = ingest_setup
    payload = (FIXTURES / fixture).read_bytes()
    if fixture == "legacy-bank.qfx":
        # A positive amount labelled DEP is still income; the amount's
        # sign, not a bank's TRNTYPE spelling, governs the Sure payload.
        payload = payload.replace(b"<TRNTYPE>DEBIT", b"<TRNTYPE>DEP").replace(
            b"-90071992547409.1234", b"27.65"
        )
    source = consume / filename
    source.write_bytes(payload)
    source.chmod(0o644)

    with dashboard() as client:
        response = client.post(
            "/api/accounts",
            json={**MAPPING, "bank_id": bank_id, "account_id": account_id},
        )
        assert response.status_code == 200
        assert response.json()["success"]

        start_worker()
        (record,) = client.get("/api/transactions").json()
        assert record["amount"] == amount
        assert record["nature"] == nature
        assert record["is_successful"]

        (archived,) = (consume / "processed").rglob(f"*{source.suffix}")
        assert archived.read_bytes() == payload
        assert stat.S_IMODE(archived.stat().st_mode) == 0o600

        # Reimporting the same source targets the same archive date range.
        # The first archive inode and original bytes must remain intact.
        previous_inode = archived.stat().st_ino
        source.write_bytes(payload)
        source.chmod(0o644)
        start_worker()
        stats = client.get("/api/stats")
        assert stats.status_code == 200
        assert re.fullmatch(r"qfx#[0-9a-f]{4}-[0-9a-f]{4}", stats.json()["last_file"])

    output = capsys.readouterr()
    for surface in (
        output.out,
        output.err,
        stats.text,
        (data / "stats.json").read_text(),
    ):
        for private in (
            filename,
            "Synthetic Bank Owner",
            "Synthetic Card Owner",
            amount,
            account_id,
        ):
            assert private not in surface

    assert metrics(data) == {"processed": 2, "success": 2, "failed": 0}
    assert not source.exists()
    archived_files = set((consume / "processed").rglob(f"*{source.suffix}"))
    assert len(archived_files) == 2
    assert archived in archived_files
    assert archived.stat().st_ino == previous_inode
    for archived_file in archived_files:
        assert archived_file.read_bytes() == payload
        assert stat.S_IMODE(archived_file.stat().st_mode) == 0o600
    assert not list((consume / "failed").rglob("*.qfx"))
    assert sure.lookups[0]["account_ids[]"] == [REMOTE_ACCOUNT]
    assert sure.lookups[0]["start_date"] == [date]
    assert sure.lookups[0]["end_date"] == [date]
    (remote,) = sure.delivered
    assert remote["account_id"] == REMOTE_ACCOUNT
    assert remote["date"] == date
    assert remote["currency"].upper() == currency
    assert remote["amount"] == amount
    assert remote["nature"] == nature


@pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")
def test_worker_quarantines_malformed_qfx_without_exposing_contents(
    ingest_setup, capsys
):
    consume, data, sure, dashboard = ingest_setup
    filename = "Synthetic Statement Owner 2026-03 199.25.qfx"
    malformed_amount = b"ordinary private synthetic detail"
    payload = (
        (FIXTURES / "xml-card.qfx").read_bytes().replace(b"-12.3400", malformed_amount)
    )
    source = consume / filename
    source.write_bytes(payload)
    source.chmod(0o644)

    with dashboard() as client:
        start_worker()
        stats = client.get("/api/stats")
        assert stats.status_code == 200
        assert stats.json()["last_error"] == "parse_error"
        assert re.fullmatch(r"qfx#[0-9a-f]{4}-[0-9a-f]{4}", stats.json()["last_file"])
        assert client.get("/api/transactions").json() == []

    output = capsys.readouterr()
    for surface in (
        output.out,
        output.err,
        stats.text,
        (data / "stats.json").read_text(),
    ):
        for private in (
            "Synthetic Statement Owner",
            "199.25",
            malformed_amount.decode(),
        ):
            assert private not in surface
    assert metrics(data) == {"processed": 1, "success": 0, "failed": 1}
    assert not source.exists()
    assert not sure.lookups
    assert not sure.delivered
    assert not list((consume / "processed").rglob("*.qfx"))
    (archived,) = (consume / "failed").rglob("*.qfx")
    assert archived.read_bytes() == payload
    assert stat.S_IMODE(archived.stat().st_mode) == 0o600
