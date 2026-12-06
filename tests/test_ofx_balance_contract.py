from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from core.statement_balance import (
    BalancePoint,
    BalanceReason,
    BalanceScope,
    BalanceStatus,
    BalanceWindow,
)

FIXTURES = Path(__file__).parent / "fixtures" / "qfx"
OPENING_ON = date(2026, 2, 28)
CLOSING_ON = date(2026, 3, 31)


@pytest.fixture
def balance_adapter(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "worker"))
    from parsers.ofx_balance import check_parsed_statement_balance
    from parsers.parser import Parser

    return Parser().parse, check_parsed_statement_balance


@pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")
@pytest.mark.parametrize(
    ("filename", "account", "currency", "amount_tag", "balance"),
    [
        ("legacy-bank.qfx", "000001234", "USD", b"-90071992547409.1234", "87.6600"),
        ("xml-card.qfx", "000004321", "CAD", b"-12.3400", "87.6600"),
    ],
)
def test_parser_dates_reconcile_only_with_independent_coverage(
    balance_adapter, tmp_path, filename, account, currency, amount_tag, balance
):
    parse, check = balance_adapter
    path = tmp_path / filename
    payload = (FIXTURES / filename).read_bytes().replace(amount_tag, b"-12.3400")
    ledger = (
        f"<LEDGERBAL><BALAMT>{balance}</BALAMT>"
        "<DTASOF>20260331180000</DTASOF></LEDGERBAL>"
    ).encode("ascii")
    path.write_bytes(payload.replace(b"</BANKTRANLIST>", b"</BANKTRANLIST>" + ledger))
    rows = parse(path)
    (row,) = rows
    assert isinstance(row["source"]["posted_at"], datetime)
    assert isinstance(row["source"]["ledger_balance_at"], datetime)
    scope = BalanceScope(account, currency)
    opening = BalancePoint(scope, OPENING_ON, Decimal("100.00"))

    unavailable = check(
        scope,
        rows=rows,
        opening=opening,
        window=BalanceWindow(OPENING_ON, CLOSING_ON),
    )
    assert unavailable.status is BalanceStatus.UNAVAILABLE
    assert unavailable.reason is BalanceReason.UNCONFIRMED_COVERAGE

    window = BalanceWindow(OPENING_ON, CLOSING_ON, complete=True)
    result = check(scope, rows=rows, opening=opening, window=window)
    assert result.status is BalanceStatus.VERIFIED
    assert result.expected_closing.as_tuple() == Decimal(balance).as_tuple()
    assert result.transaction_count == 1

    # A timestamp wired into a date field is not an out-of-range posting.
    for wrong_field, raw_field in (
        ("posted_on", "posted_at"),
        ("ledger_balance_on", "ledger_balance_at"),
    ):
        wrong = {
            **row,
            "source": {**row["source"], wrong_field: row["source"][raw_field]},
        }
        failure = check(scope, rows=[wrong], opening=opening, window=window)
        assert failure.status is BalanceStatus.FAILED
        assert failure.reason is BalanceReason.INVALID_INPUT

    out_of_window = {**row, "source": {**row["source"], "posted_on": OPENING_ON}}
    assert (
        check(scope, rows=[out_of_window], opening=opening, window=window).reason
        is BalanceReason.OUT_OF_WINDOW
    )

    # Missing balance stays unavailable even with supplied coverage dates.
    result = check(scope, rows=rows, opening=None, window=window)
    assert result.reason is BalanceReason.MISSING_BALANCE


def test_rows_from_multiple_statements_are_not_coalesced(balance_adapter):
    parse, check = balance_adapter
    (row,) = parse(FIXTURES / "legacy-bank.qfx")
    other = {**row, "source": {**row["source"], "statement_number": 2}}
    result = check(
        BalanceScope("000001234", "USD"),
        rows=[row, other],
        opening=None,
        window=None,
    )
    assert result.status is BalanceStatus.FAILED
    assert result.reason is BalanceReason.INVALID_INPUT
