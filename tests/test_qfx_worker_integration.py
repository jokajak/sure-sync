"""Run the real worker against a synthetic Sure HTTP transport."""

from decimal import Decimal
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
            "bank.QFX",
            "123456780",
            "000001234",
            "2026-03-15",
            "USD",
            Decimal("27.65"),
            "income",
        ),
        (
            "xml-card.qfx",
            "card.qfx",
            "",
            "000004321",
            "2026-03-17",
            "CAD",
            Decimal("12.34"),
            "expense",
        ),
    ],
)
def test_worker_delivers_and_archives_qfx(
    ingest_setup, fixture, filename, bank_id, account_id, date, currency, amount, nature
):
    consume, data, sure, dashboard = ingest_setup
    payload = (FIXTURES / fixture).read_bytes()
    if fixture == "legacy-bank.qfx":
        # Use a conventional credit representable by both the current
        # legacy transport and the eventual exact-money transport.
        payload = payload.replace(b"<TRNTYPE>DEBIT", b"<TRNTYPE>CREDIT").replace(
            b"-90071992547409.1234", b"27.65"
        )
    source = consume / filename
    source.write_bytes(payload)

    with dashboard() as client:
        response = client.post(
            "/api/accounts",
            json={**MAPPING, "bank_id": bank_id, "account_id": account_id},
        )
        assert response.status_code == 200
        assert response.json()["success"]

        start_worker()

    assert metrics(data) == {"processed": 1, "success": 1, "failed": 0}
    assert not source.exists()
    (archived,) = (consume / "processed").rglob(f"*{source.suffix}")
    assert archived.read_bytes() == payload
    assert not list((consume / "failed").rglob("*.qfx"))
    assert sure.lookups[0]["account_ids[]"] == [REMOTE_ACCOUNT]
    assert sure.lookups[0]["start_date"] == [date]
    assert sure.lookups[0]["end_date"] == [date]
    (remote,) = sure.delivered
    assert remote["account_id"] == REMOTE_ACCOUNT
    assert remote["date"] == date
    assert remote["currency"].upper() == currency
    # Leave the wire sign convention and lossless storage to #43's tests.
    assert Decimal(str(remote["amount"])).copy_abs() == amount
    assert remote["nature"] == nature
