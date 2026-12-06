"""Exact monetary precision, end to end (issue #3)."""

import io
import json
import os
import tempfile
from decimal import Decimal, localcontext

# Configure the app before importing it: core.config / core.db read these at
# import time and the engine points at DATA_PATH.
_DATA_DIR = tempfile.mkdtemp(prefix="sure-sync-test-money-")
os.environ["DATA_PATH"] = _DATA_DIR
os.environ.setdefault("API_URL", "http://sure.invalid/api/v1")
os.environ.setdefault("API_KEY", "test-key")

import pytest  # noqa: E402
from ofxparse import OfxParser  # noqa: E402
from sqlmodel import Session, select  # noqa: E402

from core.clients.base_client import BaseClient  # noqa: E402
from core.clients.transactions_client import TransactionsClient  # noqa: E402
from core.models.creation_result import (  # noqa: E402
    CREATED,
    DUPLICATE,
    REVIEW_NEEDED,
    CreationResult,
)
from core.models.transaction import Transaction  # noqa: E402
from core.money import (  # noqa: E402
    EXACT,
    MINOR_UNIT,
    UNSIGNED_MINOR_UNIT,
    AmountError,
    amounts_match,
    ofx_amount_to_nature,
    parse_decimal,
    sure_entry_amount_from_payload,
    to_api_string,
    to_sure_entry_amount,
    validate_sure_amount,
)

# ---------------------------------------------------------------- parsing


@pytest.mark.parametrize(
    "value, expected",
    [
        ("0", Decimal("0")),
        ("  5.10 ", Decimal("5.10")),
        ("-12.34", Decimal("-12.34")),
        ("+7", Decimal("7")),
        (".5", Decimal("0.5")),
        (42, Decimal("42")),
        (Decimal("1.2300"), Decimal("1.2300")),
    ],
)
def test_parse_decimal_accepts(value, expected):
    result = parse_decimal(value)
    assert result == expected
    assert str(result) == str(expected)  # exponent/trailing zeros preserved


@pytest.mark.parametrize(
    "value",
    [
        0.1,
        1.0,
        True,
        None,
        "",
        "   ",
        "NaN",
        "nan",
        "Infinity",
        "-inf",
        "1e5",
        "$1,234.56",
        "1,234.56",
        "1.234,56",
        "12abc",
        "--1",
        "1.2.3",
        Decimal("NaN"),
        Decimal("Infinity"),
    ],
)
def test_parse_decimal_rejects(value):
    with pytest.raises(AmountError):
        parse_decimal(value)


def test_trailing_zeros_round_trip_exactly():
    assert to_api_string(Decimal("5.10")) == "5.10"
    assert to_api_string("5.10") == "5.10"
    assert parse_decimal(to_api_string(Decimal("5.10"))) == Decimal("5.1")


def test_to_api_string_is_fixed_point():
    assert to_api_string(Decimal("1E+3")) == "1000"
    assert to_api_string(Decimal("1E-4")) == "0.0001"
    assert to_api_string(Decimal("-0.00")) == "0.00"


# ------------------------------------------------------------- Sure limits


@pytest.mark.parametrize(
    "value",
    [
        "0",
        "-0.00",
        "1.2300",
        "1.23000000",
        "0.0001",
        "-99.9999",
        "999999999999999",
        "12345678901.2345",
        "100000000000000.0",
    ],
)
def test_validate_sure_amount_ok(value):
    assert validate_sure_amount(Decimal(value)) == Decimal(value)


@pytest.mark.parametrize(
    "value",
    [
        "0.00001",  # 5 fractional digits
        "1.23456",
        "1000000000000000",  # 16 integer digits: beyond decimal(19,4)
        "123456789012345.6789",  # fits decimal(19,4) but 19 significant
        # digits do not survive Sure's to_f
        "1234567890123.456",  # 16 significant digits
    ],
)
def test_validate_sure_amount_rejects(value):
    with pytest.raises(AmountError):
        validate_sure_amount(Decimal(value))


# ------------------------------------------- decimal context independence


OVERPRECISE = [
    # 40 integer digits: beyond the default 28-digit context.
    "1234567890123456789012345678901234567890",
    # Rounds to 0.1 at 28 digits, which would pass validation if the
    # validator normalized (rounded) before counting digits.
    "0.1000000000000000000000000000000000001",
    "-12345.670000000000000000000000000000000001",
]


@pytest.mark.parametrize("value", OVERPRECISE)
def test_overprecise_amounts_are_rejected_not_rounded(value):
    with pytest.raises(AmountError):
        validate_sure_amount(Decimal(value))
    with pytest.raises(AmountError):
        Transaction.from_ofx_data(
            "acc-1", {"amount": Decimal(value), "currency": "USD"}
        )
    # Encoding never rounds either, even beyond the context precision.
    assert to_api_string(Decimal(value)) == value


def test_overprecise_amount_is_never_sent():
    base = FakeBase()
    client = TransactionsClient(base)
    result = client.create(
        Transaction("acc-1", "2024-01-02", Decimal(OVERPRECISE[1]), "X", currency="USD")
    )
    assert not result.is_successful
    assert base.posts == [] and base.gets == []


def test_low_ambient_precision_does_not_change_results():
    amount = Decimal("12345.67")
    with localcontext() as ctx:
        ctx.prec = 3
        assert validate_sure_amount(amount) == amount
        assert str(validate_sure_amount(Decimal("12345.6700"))) == "12345.6700"
        assert to_api_string(amount) == "12345.67"
        assert to_api_string(Decimal("-0.00")) == "0.00"
        assert ofx_amount_to_nature(amount) == (amount, "income")
        assert str(ofx_amount_to_nature(Decimal("-12345.67"))[0]) == "12345.67"
        assert str(to_sure_entry_amount(amount, "income")) == "-12345.67"
        assert str(to_sure_entry_amount(Decimal("-12345.67"), "expense")) == "12345.67"
        txn = Transaction.from_ofx_data(
            "acc-1", {"amount": Decimal("-12345.67"), "currency": "USD"}
        )
        assert txn.to_json()["amount"] == "12345.67"
        assert txn.nature == "expense"
        assert sure_entry_amount_from_payload(
            {"signed_amount_cents": 1234567, "currency": "USD"}
        ) == (Decimal("-12345.67"), MINOR_UNIT)
        assert amounts_match(amount, Decimal("12345.674"), MINOR_UNIT, "USD")
        assert not amounts_match(amount, Decimal("12345.68"), MINOR_UNIT, "USD")
        assert amounts_match(amount.copy_negate(), amount, UNSIGNED_MINOR_UNIT, "USD")
        # Validation still rejects by the real digit count, not a rounded one.
        with pytest.raises(AmountError):
            validate_sure_amount(Decimal("1.23456"))

        base = FakeBase(
            [{"name": "Pay", "currency": "USD", "amount_decimal": "-12345.6700"}]
        )
        client = TransactionsClient(base)
        txn = Transaction(
            "acc-1", "2024-01-02", amount, "Pay", currency="USD", nature="income"
        )
        assert client.exists(txn) is True
        assert base.gets[0][1]["min_amount"] == "-12345.67"


# ------------------------------------------------------------ OFX mapping


@pytest.mark.parametrize(
    "amount, expected",
    [
        (Decimal("100.10"), (Decimal("100.10"), "income")),
        (Decimal("-42.50"), (Decimal("42.50"), "expense")),
        (Decimal("0.00"), (Decimal("0.00"), "expense")),
    ],
)
def test_ofx_amount_to_nature(amount, expected):
    assert ofx_amount_to_nature(amount) == expected


@pytest.mark.parametrize(
    "trntype, amount, nature",
    [
        ("dep", "100.10", "income"),
        ("int", "0.37", "income"),
        ("credit", "250.00", "income"),
        ("directdep", "1500.00", "income"),
        ("debit", "-12.34", "expense"),
        ("pos", "-5.10", "expense"),
        ("pos", "19.99", "income"),  # refund at point of sale
        ("credit", "-3.00", "expense"),  # sign wins over TRNTYPE
    ],
)
def test_from_ofx_data_uses_sign(trntype, amount, nature):
    txn = Transaction.from_ofx_data(
        "acc-1",
        {
            "type": trntype,
            "amount": Decimal(amount),
            "date": None,
            "description": "x",
            "currency": "USD",
        },
    )
    assert txn.nature == nature
    assert txn.amount == abs(Decimal(amount))
    assert isinstance(txn.amount, Decimal)


def test_from_ofx_data_rejects_unrepresentable_amount():
    with pytest.raises(AmountError):
        Transaction.from_ofx_data(
            "acc-1", {"type": "debit", "amount": Decimal("-1.23456"), "currency": "USD"}
        )


OFX_SAMPLE = """OFXHEADER:100
DATA:OFXSGML
VERSION:102
SECURITY:NONE
ENCODING:USASCII
CHARSET:1252
COMPRESSION:NONE
OLDFILEUID:NONE
NEWFILEUID:NONE

<OFX>
<SIGNONMSGSRSV1><SONRS><STATUS><CODE>0<SEVERITY>INFO</STATUS>
<DTSERVER>20240105<LANGUAGE>ENG</SONRS></SIGNONMSGSRSV1>
<BANKMSGSRSV1><STMTTRNRS><TRNUID>1<STATUS><CODE>0<SEVERITY>INFO</STATUS>
<STMTRS><CURDEF>USD
<BANKACCTFROM><BANKID>123<ACCTID>456<ACCTTYPE>CHECKING</BANKACCTFROM>
<BANKTRANLIST><DTSTART>20240101<DTEND>20240105
<STMTTRN><TRNTYPE>DEP<DTPOSTED>20240102<TRNAMT>100.10<FITID>1<NAME>Deposit</STMTTRN>
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20240103<TRNAMT>-5.10<FITID>2<NAME>Coffee</STMTTRN>
</BANKTRANLIST>
<LEDGERBAL><BALAMT>95.00<DTASOF>20240105</LEDGERBAL>
</STMTRS></STMTTRNRS></BANKMSGSRSV1>
</OFX>
"""


def test_real_ofx_dep_is_income_and_exact():
    ofx = OfxParser.parse(io.BytesIO(OFX_SAMPLE.encode()))
    txns = ofx.account.statement.transactions
    mapped = [
        Transaction.from_ofx_data(
            "acc-1",
            {
                "type": t.type,
                "amount": t.amount,
                "date": t.date,
                "description": t.payee,
                "currency": "USD",
            },
        )
        for t in txns
    ]
    assert [(m.nature, m.to_json()["amount"]) for m in mapped] == [
        ("income", "100.10"),
        ("expense", "5.10"),
    ]


def test_to_json_is_serializable_with_string_amount():
    txn = Transaction(
        "acc-1",
        "2024-01-02",
        Decimal("5.10"),
        "Coffee",
        currency="USD",
        nature="expense",
    )
    data = txn.to_json()
    assert data["amount"] == "5.10"
    assert data["nature"] == "expense"
    assert json.loads(json.dumps(data))["amount"] == "5.10"


def test_transaction_rejects_float_amount():
    with pytest.raises(AmountError):
        Transaction("acc-1", "2024-01-02", 5.1, "Coffee")


# ------------------------------------------------------------- read-back


def test_read_back_prefers_amount_decimal():
    payload = {
        "amount": "$1,234.57",
        "amount_cents": 123457,
        "signed_amount_cents": -123457,
        "amount_decimal": "1234.5678",
        "classification": "expense",
        "currency": "USD",
    }
    assert sure_entry_amount_from_payload(payload) == (Decimal("1234.5678"), EXACT)


def test_read_back_signed_cents_fallback():
    income = {"signed_amount_cents": 10010, "currency": "USD"}
    assert sure_entry_amount_from_payload(income) == (Decimal("-100.10"), MINOR_UNIT)
    jpy = {"signed_amount_cents": -500, "currency": "JPY"}
    assert sure_entry_amount_from_payload(jpy) == (Decimal("500"), MINOR_UNIT)


def test_read_back_localized_last_resort():
    amount, precision = sure_entry_amount_from_payload({"amount": "1.234,56 €"})
    assert (amount, precision) == (Decimal("1234.56"), UNSIGNED_MINOR_UNIT)
    assert sure_entry_amount_from_payload({}) == (None, None)


def test_amounts_match():
    assert amounts_match(Decimal("5.1"), Decimal("5.1000"), EXACT)
    assert not amounts_match(Decimal("5.1"), Decimal("5.1001"), EXACT)
    assert amounts_match(Decimal("5.125"), Decimal("5.13"), MINOR_UNIT, "USD")
    assert not amounts_match(Decimal("-5.10"), Decimal("5.10"), MINOR_UNIT, "USD")
    assert amounts_match(Decimal("-5.10"), Decimal("5.10"), UNSIGNED_MINOR_UNIT, "USD")
    assert not amounts_match(Decimal("1"), None, EXACT)


def test_to_sure_entry_amount():
    assert to_sure_entry_amount(Decimal("100.10"), "income") == Decimal("-100.10")
    assert to_sure_entry_amount(Decimal("5.10"), "expense") == Decimal("5.10")


# ------------------------------------------------------------- HTTP client


def _roundtrip_json(payload):
    return json.loads(json.dumps(payload))


class FakeBase(BaseClient):
    def __init__(self, existing=None):
        super().__init__("http://sure.invalid/api/v1", "k")
        self.existing = existing or []
        self.gets = []
        self.posts = []

    def get(self, path, params=None):
        self.gets.append((path, dict(params or {})))
        return {"transactions": self.existing}

    def post(self, path, json=None):
        # Same constraint as requests' json=: must be JSON-serializable.
        self.posts.append((path, _roundtrip_json(json)))
        return {"id": "new"}


def test_create_zero_amount_returns_creation_result():
    base = FakeBase()
    client = TransactionsClient(base)
    txn = Transaction(
        "acc-1",
        "2024-01-02",
        Decimal("0.00"),
        "Fee waived",
        currency="USD",
        nature="expense",
    )
    result = client.create(txn)
    assert isinstance(result, CreationResult)
    assert result.is_successful and not result.is_duplicate
    assert base.posts[0][1]["transaction"]["amount"] == "0.00"
    params = base.gets[0][1]
    assert params["min_amount"] == params["max_amount"] == "0.00"
    assert "type" not in params  # Sure's type filter excludes zero amounts


def test_create_missing_field_returns_creation_result():
    client = TransactionsClient(FakeBase())
    result = client.create(Transaction("acc-1", "2024-01-02", Decimal("1"), ""))
    assert isinstance(result, CreationResult)
    assert not result.is_successful


def test_create_rejects_unrepresentable_amount_without_sending():
    base = FakeBase()
    client = TransactionsClient(base)
    result = client.create(
        Transaction("acc-1", "2024-01-02", Decimal("1.23456"), "X", currency="USD")
    )
    assert isinstance(result, CreationResult)
    assert not result.is_successful
    assert base.posts == [] and base.gets == []


def test_exists_sends_signed_string_filters_and_compares_exactly():
    existing = [
        {
            "name": "Salary",
            "currency": "usd",
            "amount": "$100.10",
            "signed_amount_cents": 10010,
            "amount_decimal": "-100.1000",
        }
    ]
    base = FakeBase(existing)
    client = TransactionsClient(base)
    txn = Transaction(
        "acc-1",
        "2024-01-02",
        Decimal("100.10"),
        "Salary",
        currency="USD",
        nature="income",
    )
    assert client.exists(txn) is True
    params = base.gets[0][1]
    assert params["min_amount"] == "-100.10"
    assert params["type"] == "income"

    other = Transaction(
        "acc-1",
        "2024-01-02",
        Decimal("100.1001"),
        "Salary",
        currency="USD",
        nature="income",
    )
    assert client.exists(other) is False


def test_exists_handles_missing_currency():
    base = FakeBase([{"name": "X", "currency": None, "amount_decimal": "1.00"}])
    client = TransactionsClient(base)
    assert (
        client.exists(
            Transaction("acc-1", "2024-01-02", Decimal("1"), "X", currency="USD")
        )
        is False
    )
    assert client.exists(Transaction("acc-1", "2024-01-02", Decimal("1"), "X")) is True


class SureFilteringBase(FakeBase):
    """Applies Sure's strict type and signed amount filters to ``existing``."""

    def get(self, path, params=None):
        self.gets.append((path, dict(params or {})))
        rows = []
        for row in self.existing:
            entry = Decimal(row["amount_decimal"])
            if "type" in params and (entry < 0) != (params["type"] == "income"):
                continue
            if entry != Decimal(params["min_amount"]):
                continue
            rows.append(row)
        return {"transactions": rows}


def _deposit():
    return Transaction(
        "acc-1",
        "2024-01-02",
        Decimal("100.10"),
        "Salary",
        currency="USD",
        nature="income",
    )


def test_create_flags_legacy_opposite_sign_row_for_review_without_posting():
    # Pre-#3 releases posted this DEP as an expense (positive entry amount).
    base = SureFilteringBase(
        [{"name": "Salary", "currency": "USD", "amount_decimal": "100.1000"}]
    )
    client = TransactionsClient(base)

    result = client.create(_deposit())

    assert result.status == REVIEW_NEEDED and result.needs_review
    assert not result.is_successful and not result.is_duplicate
    assert result.message == "review needed: legacy opposite-sign candidate"
    assert base.posts == []
    assert [(p["type"], p["min_amount"]) for _path, p in base.gets] == [
        ("income", "-100.10"),
        ("expense", "100.10"),
    ]


def test_create_same_sign_duplicate_does_not_look_for_legacy_rows():
    base = SureFilteringBase(
        [
            {"name": "Salary", "currency": "USD", "amount_decimal": "-100.10"},
            {"name": "Salary", "currency": "USD", "amount_decimal": "100.10"},
        ]
    )
    result = TransactionsClient(base).create(_deposit())
    assert (result.is_duplicate, result.status) == (True, DUPLICATE)
    assert len(base.gets) == 1 and base.posts == []


def test_create_posts_when_no_candidate_in_either_direction():
    base = SureFilteringBase(
        [{"name": "Other", "currency": "USD", "amount_decimal": "100.10"}]
    )
    result = TransactionsClient(base).create(_deposit())
    assert (result.is_successful, result.status) == (True, CREATED)
    assert len(base.gets) == 2 and len(base.posts) == 1


def test_creation_result_status_is_optional():
    result = CreationResult(is_successful=True, is_duplicate=False)
    assert result.status is None and not result.needs_review


# --------------------------------------------------------------- database


def test_db_round_trip_is_exact(monkeypatch, tmp_path):
    from core.db import get_engine, init_db
    from core.models.transaction_db import Transaction as TransactionDb
    from core.services import transaction_service

    # A private, fully migrated database (Alembic head), not create_all.
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'money.db'}")
    init_db()
    engine = get_engine()
    amounts = [
        Decimal("5.10"),
        Decimal("0.0001"),
        Decimal("12345678901.2345"),
        Decimal("0"),
    ]
    for i, amount in enumerate(amounts):
        txn = Transaction(
            "acc-1",
            "2024-01-02",
            amount,
            f"t{i}",
            description=f"t{i}",
            currency="USD",
            nature="expense",
        )
        transaction_service.create_transaction(
            1, txn, CreationResult(is_successful=True, is_duplicate=False)
        )

    with Session(engine) as session:
        rows = session.exec(select(TransactionDb).order_by(TransactionDb.id)).all()
    assert [r.amount for r in rows] == ["5.10", "0.0001", "12345678901.2345", "0"]
    assert [r.amount_decimal for r in rows] == amounts
    assert json.dumps([r.model_dump(mode="json") for r in rows])
    engine.dispose()
