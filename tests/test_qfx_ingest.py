from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest
from ofxparse import OfxParserException
from watchdog.events import DirCreatedEvent, FileCreatedEvent

FIXTURES = Path(__file__).parent / "fixtures" / "qfx"


@pytest.fixture
def worker_entry_points(monkeypatch):
    # Running worker/main.py adds the worker folder to Python's import path.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "worker"))
    from handlers import ofx_handler
    from parsers.parser import Parser

    monkeypatch.setattr(ofx_handler.intake_readiness, "sleep", lambda _: None)
    return ofx_handler.OFXHandler, Parser()


@pytest.mark.parametrize("suffix", [".ofx", ".OFX", ".qfx", ".QfX"])
def test_existing_statements_use_the_same_parser(worker_entry_points, tmp_path, suffix):
    handler_type, parser = worker_entry_points
    source = (FIXTURES / "legacy-bank.qfx").read_text(encoding="ascii")
    # A declared legacy encoding can carry non-ASCII characters even when
    # Python's default file encoding is UTF-8.
    (tmp_path / f"bank.march{suffix}").write_bytes(
        source.replace("Test Merchant", "Café Example").encode("cp1252")
    )
    parsed = []
    handler_type(lambda path: parsed.extend(parser.parse(path))).process_existing_files(
        tmp_path
    )

    (row,) = parsed
    expected = {
        "bank_id": "123456780",
        "account_id": "000001234",
        "transaction_id": "synthetic-bank-001",
        "type": "debit",
        "date": datetime(2026, 3, 15, 12),
        "amount": Decimal("-90071992547409.1234"),
        "description": "Synthetic bank debit",
        "payee": "Café Example",
        "currency": "usd",
    }
    assert {key: row[key] for key in expected} == expected
    assert isinstance(row["amount"], Decimal)


@pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")
@pytest.mark.parametrize("byte_prefix", [b"", b"\xef\xbb\xbf"])
def test_new_qfx_card_statement_preserves_parsed_fields(
    worker_entry_points, tmp_path, byte_prefix
):
    handler_type, parser = worker_entry_points
    path = tmp_path / "credit-card.QFX"
    path.write_bytes(byte_prefix + (FIXTURES / "xml-card.qfx").read_bytes())
    parsed = []
    handler_type(lambda p: parsed.extend(parser.parse(p))).on_created(
        FileCreatedEvent(str(path))
    )

    (row,) = parsed
    assert row["account_id"] == "000004321"
    assert row["transaction_id"] == "synthetic-card-001"
    assert row["amount"].as_tuple() == Decimal("-12.3400").as_tuple()
    assert row["currency"] == "cad"
    assert row["payee"] == "Café Example"


def test_non_statements_are_ignored(worker_entry_points, tmp_path):
    handler_type, parser = worker_entry_points
    passed = []
    handler = handler_type(passed.append)
    for name in ("statement.qfx.part", "report.txt", ".hidden.QFX", "no-extension"):
        path = tmp_path / name
        path.touch()
        handler.on_created(FileCreatedEvent(str(path)))

    directory = tmp_path / "folder.QFX"
    directory.mkdir()
    handler.on_created(DirCreatedEvent(str(directory)))
    handler.process_existing_files(tmp_path)
    assert passed == []
    with pytest.raises(ValueError, match="No parser available"):
        parser.parse(tmp_path / "statement.qfx.part")


def test_qfx_with_malformed_amount_is_rejected(worker_entry_points, tmp_path):
    _, parser = worker_entry_points
    path = tmp_path / "malformed.qfx"
    source = (FIXTURES / "legacy-bank.qfx").read_bytes()
    path.write_bytes(source.replace(b"-90071992547409.1234", b"not-a-number"))

    with pytest.raises(OfxParserException, match="Invalid Transaction Amount"):
        parser.parse(path)


@pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")
@pytest.mark.parametrize(
    "variant", ["leading-space", "windows-1252", "headerless", "root-only"]
)
def test_qfx_xml_encoding_variants(worker_entry_points, tmp_path, variant):
    _, parser = worker_entry_points
    source = (FIXTURES / "xml-card.qfx").read_text(encoding="utf-8")
    if variant == "leading-space":
        data = b" \r\n" + source.encode("utf-8")
    elif variant == "windows-1252":
        data = source.replace("UTF-8", "windows-1252", 1).encode("cp1252")
    elif variant == "headerless":
        data = source.split("\n", 1)[1].encode("utf-8")
    else:
        data = source.split("\n", 2)[2].encode("utf-8")
    path = tmp_path / "variant.qfx"
    path.write_bytes(data)

    (row,) = parser.parse(path)
    assert row["payee"] == "Café Example"
    assert row["transaction_id"] == "synthetic-card-001"
    assert row["amount"] == Decimal("-12.34")


def test_unknown_xml_encoding_fails_instead_of_guessing(worker_entry_points, tmp_path):
    _, parser = worker_entry_points
    path = tmp_path / "unsupported.qfx"
    data = (FIXTURES / "xml-card.qfx").read_bytes()
    path.write_bytes(data.replace(b'encoding="UTF-8"', b'encoding="not-a-codec"', 1))

    with pytest.raises(OfxParserException, match="Unsupported OFX XML encoding"):
        parser.parse(path)
