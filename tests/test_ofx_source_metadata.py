from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from ofxparse import OfxParserException

FIXTURE = Path(__file__).parent / "fixtures/qfx/legacy-bank.qfx"


@pytest.fixture
def parse_bank(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "worker"))
    from parsers.ofx_parser import OfxParser

    def parse(edit):
        statement = tmp_path / "synthetic.OFX"
        statement.write_bytes(edit(FIXTURE.read_bytes()))
        return OfxParser().parse(statement, allow_missing_fitid_for_inspection=True)

    return parse


def test_preserves_account_scoped_evidence_and_declared_dates(parse_bank):
    def edit(text):
        text = text.replace(
            b"<OFX>",
            b"<OFX><SIGNONMSGSRSV1><SONRS><STATUS><CODE>0\n"
            b"<SEVERITY>INFO\n</STATUS><FI><ORG>Example FI\n<FID>123\n</FI>"
            b"<INTU.BID>9999\n</SONRS></SIGNONMSGSRSV1>",
        ).replace(b"<TRNAMT>", b"<DTUSER>20260314120000\n<TRNAMT>")
        return text.replace(
            b"</BANKTRANLIST>",
            b"</BANKTRANLIST><LEDGERBAL><BALAMT>0.00\n<DTASOF>20260331\n</LEDGERBAL>",
        )

    (row,) = parse_bank(edit)
    source = row["source"]

    assert source["fitid"] == source["raw_fitid"] == "synthetic-bank-001"
    assert source["fitid_status"] == "unique"
    assert (
        source["institution_org"],
        source["institution_fid"],
        source["intu_bid"],
    ) == (
        "Example FI",
        "123",
        "9999",
    )
    assert (source["bank_id"], source["account_id"], source["currency"]) == (
        "123456780",
        "000001234",
        "USD",
    )
    assert (source["statement_number"], source["row_number"]) == (1, 1)
    assert source["posted_at"] == datetime(2026, 3, 15, 12)
    assert source["user_at"] == datetime(2026, 3, 14, 12)
    assert source["declared_start"] == datetime(2026, 3, 1)
    assert source["declared_end"] == datetime(2026, 3, 31)
    assert source["ledger_balance"] == Decimal("0.00")
    assert source["ledger_balance_at"] == datetime(2026, 3, 31)
    assert source["posted_on"] == date(2026, 3, 15)
    assert source["declared_start_on"] == date(2026, 3, 1)
    assert source["declared_end_on"] == date(2026, 3, 31)
    assert source["ledger_balance_on"] == date(2026, 3, 31)
    assert source["raw_memo"] == "Synthetic bank debit"
    assert source["raw_payee"] == "Test Merchant"
    # Do not change the existing application-facing currency behavior.
    assert row["currency"] == "usd"


@pytest.mark.parametrize(
    ("replacement", "raw", "expected_status"),
    [
        (b"", None, "missing"),
        (b"<FITID> </FITID>\n", "", "placeholder"),
        (b"<FITID>0\n", "0", "placeholder"),
        (b"<FITID>None\n", "None", "placeholder"),
        (b"<FITID>n/a\n", "n/a", "placeholder"),
        (b"<FITID>00\n", "00", "unique"),
    ],
)
def test_missing_and_placeholder_ids_do_not_drop_rows(
    parse_bank, replacement, raw, expected_status
):
    (row,) = parse_bank(
        lambda text: text.replace(b"<FITID>synthetic-bank-001\n", replacement)
    )

    assert row["source"]["raw_fitid"] == raw
    assert row["source"]["fitid"] == (raw if expected_status == "unique" else None)
    assert row["source"]["fitid_status"] == expected_status


def test_multiple_id_tags_cannot_pick_an_identity(parse_bank):
    (row,) = parse_bank(
        lambda text: text.replace(
            b"<FITID>synthetic-bank-001\n",
            b"<FITID>synthetic-bank-001\n<FITID>another-id\n",
        ),
    )

    assert row["source"]["ambiguous_fitids"] == ("synthetic-bank-001", "another-id")
    assert row["source"]["fitid_status"] == "conflicting"
    assert row["source"]["fitid"] is None


@pytest.mark.parametrize(
    ("new_id", "memo", "expected_status"),
    [
        (b"synthetic-bank-001", b"Synthetic bank debit", "repeated"),
        (b"synthetic-bank-001", b"Different memo", "conflicting"),
        (b"synthetic-bank-002", b"Synthetic bank debit", "unique"),
    ],
)
def test_occurrences_are_preserved_with_evidence(
    parse_bank, new_id, memo, expected_status
):
    def edit(text):
        row = text[text.index(b"<STMTTRN>") : text.index(b"</BANKTRANLIST>")]
        new_row = row.replace(b"synthetic-bank-001", new_id).replace(
            b"Synthetic bank debit", memo
        )
        return text.replace(b"</BANKTRANLIST>", new_row + b"</BANKTRANLIST>")

    rows = parse_bank(edit)

    assert [row["source"]["row_number"] for row in rows] == [1, 2]
    assert [row["source"]["fitid_status"] for row in rows] == [expected_status] * 2
    expected_ids = (
        ["synthetic-bank-001", new_id.decode()]
        if expected_status == "unique"
        else [None, None]
    )
    assert [row["source"]["fitid"] for row in rows] == expected_ids


def test_same_reference_is_scoped_to_each_account(parse_bank):
    def edit(text):
        statement = text[text.index(b"<STMTTRNRS>") : text.index(b"</BANKMSGSRSV1>")]
        return text.replace(
            b"</BANKMSGSRSV1>",
            statement.replace(b"000001234", b"000006789") + b"</BANKMSGSRSV1>",
        )

    rows = parse_bank(edit)

    assert [row["source"]["statement_number"] for row in rows] == [1, 2]
    assert [row["source"]["account_id"] for row in rows] == ["000001234", "000006789"]
    assert [row["source"]["fitid"] for row in rows] == ["synthetic-bank-001"] * 2


def test_coverage_is_not_inferred_from_transaction_date(parse_bank):
    (row,) = parse_bank(
        lambda text: text.replace(b"<DTSTART>20260301\n", b"").replace(
            b"<DTEND>20260331\n", b""
        ),
    )
    assert row["source"]["declared_start"] is None
    assert row["source"]["declared_end"] is None
    assert row["source"]["posted_at"] == datetime(2026, 3, 15, 12)


def test_missing_id_does_not_allow_malformed_amount(parse_bank):
    with pytest.raises(OfxParserException, match="Invalid Transaction Amount"):
        parse_bank(
            lambda text: text.replace(b"<FITID>synthetic-bank-001\n", b"").replace(
                b"-90071992547409.1234", b"not a number"
            ),
        )


@pytest.mark.parametrize("replacement", [b"", b"<FITID> </FITID>\n", b"<FITID>\n"])
def test_worker_rejects_whole_statement_before_sure_lookup_or_write(
    monkeypatch, tmp_path, replacement
):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "worker"))
    from parsers.parser import Parser
    from processors import ofx_processor

    source = FIXTURE.read_bytes()
    row_start = source.index(b"<STMTTRN>")
    row_end = source.index(b"</BANKTRANLIST>")
    bad_row = source[row_start:row_end].replace(
        b"<FITID>synthetic-bank-001\n", replacement
    )
    path = tmp_path / "synthetic.ofx"
    # Include a valid row before the rejected one: neither is delivered.
    payload = source[:row_end] + bad_row + source[row_end:]
    path.write_bytes(payload)
    monkeypatch.setattr(ofx_processor, "FAILED_DIR", str(tmp_path / "failed"))
    monkeypatch.setattr(ofx_processor, "PROCESSED_DIR", str(tmp_path / "processed"))
    monkeypatch.setattr(ofx_processor, "DATA_PATH", str(tmp_path))
    local_write = Mock()
    monkeypatch.setattr(ofx_processor, "create_transaction", local_write)
    monkeypatch.setattr(ofx_processor, "upsert_account_sync", local_write)
    sure = Mock()
    stats = Mock()
    mapping = SimpleNamespace(
        id=1,
        account_name="Test account",
        bank_name="Test bank",
        sure_account_id="test-account",
    )
    processor = ofx_processor.OFXProcessor(
        Parser(), sure, {"123456780:000001234": mapping}, stats
    )
    processor.process(path)

    assert not sure.mock_calls
    assert not local_write.mock_calls
    assert not path.exists()
    (failed,) = (tmp_path / "failed").rglob("*.ofx")
    assert failed.read_bytes() == payload
    stats.on_failure.assert_called_once()
    error = stats.on_failure.call_args.args[1]
    assert isinstance(error, OfxParserException)
    assert str(error) == "Missing or empty FITID"
    stats.on_success.assert_not_called()
