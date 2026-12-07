from dataclasses import replace
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pytest

from core.csv_profiles import CsvProfile
from core.services.account_resolver import AccountBinding, SourceAccount

FIXTURES = Path(__file__).parent / "fixtures" / "qfx"
BANK = AccountBinding(
    SourceAccount(
        "000001234", "123456780", account_kind="bank", account_type="CHECKING"
    ),
    "synthetic-sure-account",
)
CSV = CsvProfile(
    name="synthetic",
    version=2,
    date_format="%Y-%m-%d",
    date_column="Booked",
    amount_column="Value",
    description_column="Description",
    reference_column="Check",
    currency_column="Currency",
)
BANK_TEXT = (
    (FIXTURES / "legacy-bank.qfx")
    .read_bytes()
    .replace(b"-90071992547409.1234", b"-103.1234")
)
CSV_HEADER = b"Booked,Value,Description,Check,Currency\r\n"


@pytest.fixture
def adapter(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "worker"))
    from parsers import milestone_statement

    return milestone_statement


def _write(tmp_path, raw, name="confidential-source.QFX"):
    path = tmp_path / name
    path.write_bytes(raw)
    return path


def test_qfx_exact_money_and_original_hash_without_implicit_coverage(adapter, tmp_path):
    path = _write(tmp_path, BANK_TEXT)
    result = adapter.prepare_statement(path, account_id=17, binding=BANK)
    assert result.evidence.file_sha256 == sha256(BANK_TEXT).hexdigest()
    assert result.evidence.account_id == 17
    assert result.evidence.source_format == "ofx"
    assert result.evidence.currency == "USD"
    assert (result.evidence.coverage_start, result.evidence.coverage_end) == (
        date(2026, 3, 1),
        date(2026, 3, 31),
    )
    assert not result.evidence.coverage_complete
    (row,) = result.observations
    assert row.fingerprint.account == "17"
    assert row.fingerprint.amount == Decimal("-103.1234")
    assert row.fingerprint.posted_on == date(2026, 3, 15)
    assert row.stable_ref == "synthetic-bank-001"
    assert result.display == {row.row_id: "Test Merchant"}
    assert repr(result) == "PreparedStatement()"


def test_trusted_ofx_completion_uses_declared_dates(adapter, tmp_path):
    text = BANK_TEXT.replace(b"-103.1234", b"103.1234")
    path = _write(tmp_path, text, "fake.ofx")
    result = adapter.prepare_statement(
        path, account_id=17, binding=BANK, complete_ofx=True
    )
    assert result.evidence.coverage_complete
    assert result.evidence.source_format == "ofx"
    assert result.observations[0].fingerprint.amount == Decimal("103.1234")


@pytest.mark.parametrize(
    "timestamp",
    [b"20260315000000[+9:JST]", b"20260315200000[-5:EST]"],
)
def test_ofx_uses_statement_calendar_dates(adapter, tmp_path, timestamp):
    raw = (
        BANK_TEXT.replace(b"20260315120000", timestamp)
        .replace(b"<DTSTART>20260301", b"<DTSTART>20260301000000[+9:JST]")
        .replace(b"<DTEND>20260331", b"<DTEND>20260331235959[-5:EST]")
    )
    prepared = adapter.prepare_statement(
        _write(tmp_path, raw), account_id=17, binding=BANK, complete_ofx=True
    )
    assert prepared.observations[0].fingerprint.posted_on == date(2026, 3, 15)
    assert prepared.evidence.coverage_start == date(2026, 3, 1)
    assert prepared.evidence.coverage_end == date(2026, 3, 31)


@pytest.mark.parametrize(
    "text",
    [
        BANK_TEXT.replace(b"<DTSTART>20260301\n", b""),
        BANK_TEXT.replace(b"<DTPOSTED>20260315120000", b"<DTPOSTED>20260415120000"),
    ],
)
def test_unusable_declared_dates_never_become_complete(adapter, tmp_path, text):
    with pytest.raises(
        adapter.StatementPreparationError, match="valid declared coverage"
    ):
        adapter.prepare_statement(
            _write(tmp_path, text), account_id=17, binding=BANK, complete_ofx=True
        )


@pytest.mark.parametrize(
    "text",
    [
        BANK_TEXT.replace(b"<ACCTTYPE>CHECKING", b"<ACCTTYPE>SAVINGS"),
        BANK_TEXT.replace(b"<ACCTTYPE>CHECKING", b"<ACCTTYPE>CHECKING\n<BRANCHID>09"),
        BANK_TEXT.replace(b"<ACCTID>000001234", b"<ACCTID>very-private-source-account"),
        BANK_TEXT.replace(
            b"<ACCTID>000001234", b"<ACCTID>000001234\n<ACCTID>duplicate"
        ),
    ],
)
def test_unconfirmed_or_wrong_account_never_routes(adapter, tmp_path, text):
    with pytest.raises(adapter.StatementPreparationError, match="account") as error:
        adapter.prepare_statement(_write(tmp_path, text), account_id=17, binding=BANK)
    assert "private" not in str(error.value)
    assert "000001234" not in str(error.value)


def test_does_not_accept_second_empty_statement(adapter, tmp_path):
    text = BANK_TEXT.replace(b"</STMTTRNRS>", b"<STMTRS></STMTRS></STMTTRNRS>")
    with pytest.raises(adapter.StatementPreparationError, match="exactly one"):
        adapter.prepare_statement(_write(tmp_path, text), account_id=17, binding=BANK)


@pytest.mark.parametrize(
    "text",
    [
        BANK_TEXT.replace(b"<FITID>synthetic-bank-001", b"<FITID>NULL"),
        BANK_TEXT.replace(b"<FITID>synthetic-bank-001", b"<FITID>one\n<FITID>two"),
        BANK_TEXT.replace(b"<FITID>synthetic-bank-001\n", b""),
        BANK_TEXT.replace(
            b"</BANKTRANLIST>",
            BANK_TEXT.split(b"<STMTTRN>")[1]
            .split(b"</BANKTRANLIST>")[0]
            .join([b"<STMTTRN>", b"</BANKTRANLIST>"]),
        ),
    ],
)
def test_unusable_fitids_fail_closed(adapter, tmp_path, text):
    with pytest.raises(
        adapter.StatementPreparationError, match="transaction references|parse"
    ):
        adapter.prepare_statement(_write(tmp_path, text), account_id=17, binding=BANK)


def test_csv_requires_explicit_profile_and_stays_unconfirmed(adapter, tmp_path):
    raw = CSV_HEADER + (
        b'2026-03-15,-12.3400,"Brew,  House",0001,USD\r\n'
        b'2026-03-15,-12.3400,"Brew,  House",0001,USD\r\n'
        b"2026-03-16,5.75,Refund,0001,USD\r\n"
    )
    path = _write(tmp_path, raw, "sample.CSV")
    with pytest.raises(
        adapter.StatementPreparationError, match="explicit inbox profile"
    ):
        adapter.prepare_statement(path, account_id=17, binding=BANK)
    result = adapter.prepare_statement(
        path, account_id=17, binding=BANK, csv_profile=CSV, complete_ofx=True
    )
    assert result.evidence.file_sha256 == sha256(raw).hexdigest()
    assert result.evidence.profile_name == "synthetic"
    assert result.evidence.profile_version == 2
    assert not result.evidence.coverage_complete
    assert result.evidence.coverage_start is None
    assert result.evidence.coverage_end is None
    first, second, refund = result.observations
    assert all(row.stable_ref is None for row in result.observations)
    assert first.fingerprint == second.fingerprint
    assert first.row_id != second.row_id
    assert result.display[first.row_id] == "Brew,  House"
    assert refund.fingerprint.amount == Decimal("5.75")


def test_mixed_currency_csv_rejected(adapter, tmp_path):
    raw = CSV_HEADER + b"2026-03-01,1,X,,USD\n2026-03-02,2,Y,,EUR\n"
    with pytest.raises(adapter.StatementPreparationError, match="one currency"):
        adapter.prepare_statement(
            _write(tmp_path, raw, "fake.csv"),
            account_id=17,
            binding=BANK,
            csv_profile=CSV,
        )


def test_parser_consumes_hashed_snapshot_not_replaced_inbox(
    adapter, tmp_path, monkeypatch
):
    path = _write(tmp_path, BANK_TEXT)
    real_parse = adapter.OfxParser.parse
    seen = []

    def replace_then_parse(parser, snapshot):
        assert snapshot != path
        assert snapshot.stat().st_mode & 0o777 == 0o600
        path.write_bytes(BANK_TEXT.replace(b"-103.1234", b"1.00"))
        seen.append(snapshot)
        return real_parse(parser, snapshot)

    monkeypatch.setattr(adapter.OfxParser, "parse", replace_then_parse)
    result = adapter.prepare_statement(path, account_id=17, binding=BANK)
    assert result.evidence.file_sha256 == sha256(BANK_TEXT).hexdigest()
    assert result.observations[0].fingerprint.amount == Decimal("-103.1234")
    assert seen and not seen[0].exists()


def test_symlink_and_oversized_file_are_not_opened_as_statements(
    adapter, tmp_path, monkeypatch
):
    oversized = _write(tmp_path, BANK_TEXT)
    link = tmp_path / "link.qfx"
    link.symlink_to(oversized)
    with pytest.raises(
        adapter.StatementPreparationError, match="read the statement safely"
    ):
        adapter.prepare_statement(link, account_id=17, binding=BANK)
    monkeypatch.setattr(adapter, "MAX_STATEMENT_BYTES", 4)
    with pytest.raises(adapter.StatementPreparationError, match="size limit"):
        adapter.prepare_statement(oversized, account_id=17, binding=BANK)


@pytest.mark.parametrize(
    "annotation",
    [
        b"<CURRENCY><CURRATE>0.75\n<CURSYM>EUR\n</CURRENCY>",
        b"<CORRECTFITID>old-id\n<CORRECTACTION>REPLACE",
        b"<STMTTRNP></STMTTRNP>",
        b"<CURDEF>EUR",
    ],
)
def test_unsupported_ofx_scope_and_corrections_fail_closed(
    adapter, tmp_path, annotation
):
    raw = BANK_TEXT.replace(b"</STMTTRN>", annotation + b"\n</STMTTRN>")
    with pytest.raises(adapter.StatementPreparationError, match="Unsupported OFX"):
        adapter.prepare_statement(_write(tmp_path, raw), account_id=17, binding=BANK)


def test_card_without_routing_requires_qualified_fi(adapter, tmp_path):
    text = (
        (FIXTURES / "xml-card.qfx")
        .read_bytes()
        .replace(
            b"<OFX>",
            b"<OFX><SIGNONMSGSRSV1><SONRS><STATUS><CODE>0</CODE><SEVERITY>INFO</SEVERITY>"
            b"</STATUS><DTSERVER>20260317120000</DTSERVER><LANGUAGE>ENG</LANGUAGE>"
            b"<FI><ORG>Example Credit</ORG><FID>025</FID></FI></SONRS></SIGNONMSGSRSV1>",
        )
    )
    target = AccountBinding(
        SourceAccount(
            account_id="000004321",
            institution_org="Example Credit",
            institution_fid="025",
            account_kind="credit_card",
        ),
        "card-target",
    )
    path = _write(tmp_path, text)
    result = adapter.prepare_statement(path, account_id=17, binding=target)
    assert result.evidence.currency == "CAD"
    assert next(iter(result.display.values())) == "Café Example"
    with pytest.raises(
        adapter.StatementPreparationError, match="verified inbox account"
    ):
        adapter.prepare_statement(
            path,
            account_id=17,
            binding=replace(
                target, source=replace(target.source, institution_fid="25")
            ),
        )
