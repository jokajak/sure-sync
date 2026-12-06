"""Send actual parsed bank/card evidence through the pure shared resolver."""

from dataclasses import replace
from pathlib import Path

import pytest

from core.services.account_resolver import (
    AccountBinding,
    AccountResolutionReason,
    SourceAccount,
    resolve_account,
)

FIXTURES = Path(__file__).parent / "fixtures" / "qfx"
SIGNON = (
    b"<SIGNONMSGSRSV1><SONRS><STATUS><CODE>0</CODE><SEVERITY>INFO</SEVERITY>"
    b"</STATUS><FI><ORG>Example FI</ORG><FID>0009</FID></FI></SONRS></SIGNONMSGSRSV1>"
)
BANK_SCOPE = SourceAccount(
    account_id="000001234",
    bank_id="123456780",
    account_kind="bank",
    account_type="CHECKING",
    branch_id="0007",
    account_key="09",
)
CARD_SCOPE = SourceAccount(
    account_id="000004321",
    institution_org="Example FI",
    institution_fid="0009",
    account_kind="credit_card",
    account_key="00",
)


@pytest.fixture
def read_source(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "worker"))
    from parsers.parser import Parser

    def read(fixture, configure=lambda payload: payload):
        payload = (FIXTURES / fixture).read_bytes()
        if fixture == "legacy-bank.qfx":
            payload = payload.replace(b"<ACCTID>", b"<BRANCHID>0007\n<ACCTID>")
            payload = payload.replace(
                b"</BANKACCTFROM>", b"<ACCTKEY>09\n</BANKACCTFROM>"
            )
        elif fixture == "xml-card.qfx":
            payload = payload.replace(b"<OFX>", b"<OFX>" + SIGNON)
            payload = payload.replace(
                b"</CCACCTFROM>", b"<ACCTKEY>00</ACCTKEY></CCACCTFROM>"
            )
        path = tmp_path / fixture
        path.write_bytes(configure(payload))
        (row,) = Parser().parse(path)
        return row["source"]

    return read


@pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")
@pytest.mark.parametrize(
    ("fixture", "binding"),
    [("legacy-bank.qfx", BANK_SCOPE), ("xml-card.qfx", CARD_SCOPE)],
)
def test_exact_qualified_account_matches_and_wrong_account_does_not(
    read_source, fixture, binding
):
    source = read_source(fixture)
    assert source["account_evidence_status"] == "observed"
    evidence = source["account_evidence"]
    assert evidence == binding
    assert binding.account_id not in repr(evidence)
    assert (
        resolve_account(
            evidence, [AccountBinding(binding, "safe-target")]
        ).sure_account_id
        == "safe-target"
    )

    wrong_id = replace(binding, account_id="different")
    assert (
        resolve_account(evidence, [AccountBinding(wrong_id, "wrong")]).reason
        is AccountResolutionReason.NO_MAPPING
    )
    wrong_kind = replace(
        binding,
        account_kind="bank" if binding.account_kind == "credit_card" else "credit_card",
    )
    assert (
        resolve_account(evidence, [AccountBinding(wrong_kind, "wrong")]).reason
        is AccountResolutionReason.CONFLICTING_QUALIFIER
    )
    legacy = replace(
        binding, account_kind=None, account_type=None, branch_id=None, account_key=None
    )
    assert (
        resolve_account(evidence, [AccountBinding(legacy, "legacy")]).reason
        is AccountResolutionReason.LEGACY_ATTESTATION_REQUIRED
    )


def test_missing_qualifier_is_not_guessed(read_source):
    source = read_source(
        "legacy-bank.qfx", lambda payload: payload.replace(b"<ACCTTYPE>CHECKING\n", b"")
    )
    evidence = source["account_evidence"]
    assert evidence.account_kind == "bank"
    assert evidence.account_type is None
    assert (
        resolve_account(evidence, [AccountBinding(BANK_SCOPE, "wrong")]).reason
        is AccountResolutionReason.UNCONFIRMED_QUALIFIERS
    )


@pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")
@pytest.mark.parametrize(
    ("fixture", "original", "replacement"),
    [
        ("legacy-bank.qfx", b"<ACCTKEY>09\n", b"<ACCTKEY>09\n<ACCTKEY>10\n"),
        ("legacy-bank.qfx", b"<BRANCHID>0007\n", b"<BRANCHID>0007\n<BRANCHID>0007\n"),
        (
            "legacy-bank.qfx",
            b"<BANKID>123456780\n",
            b"<BANKID>123456780\n<BANKID>123456781\n",
        ),
        ("legacy-bank.qfx", b"<ACCTTYPE>CHECKING", b"<ACCTTYPE>UNKNOWN"),
        ("xml-card.qfx", b"</CCACCTFROM>", b"<BRANCHID>1</BRANCHID></CCACCTFROM>"),
        (
            "xml-card.qfx",
            b"</CCACCTFROM>",
            b"</CCACCTFROM><BANKACCTFROM><ACCTID>000004321</ACCTID></BANKACCTFROM>",
        ),
        (
            "xml-card.qfx",
            b"</FI>",
            b"</FI><FI><ORG>Another FI</ORG><FID>0008</FID></FI>",
        ),
        (
            "xml-card.qfx",
            b"</CCACCTFROM>",
            b"</CCACCTFROM><ACCTID>off-aggregate</ACCTID>",
        ),
    ],
)
def test_repeated_conflicting_or_misplaced_qualifiers_are_not_routing_evidence(
    read_source, fixture, original, replacement
):
    source = read_source(
        fixture, lambda payload: payload.replace(original, replacement)
    )
    assert source["account_evidence_status"] == "ambiguous"
    assert source["account_evidence"] is None


@pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")
def test_missing_account_from_aggregate_provides_no_evidence(read_source):
    source = read_source(
        "xml-card.qfx",
        lambda payload: payload.replace(b"CCACCTFROM", b"UNRECOGNISED"),
    )
    assert source["account_evidence_status"] == "missing"
    assert source["account_evidence"] is None


@pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")
@pytest.mark.parametrize(
    ("fixture", "binding", "transaction_type", "recipient"),
    [
        (
            "legacy-bank.qfx",
            BANK_SCOPE,
            b"<TRNTYPE>DEBIT",
            b"<BANKACCTTO><BANKID>777000010\n<ACCTID>00000999\n"
            b"<ACCTTYPE>SAVINGS\n</BANKACCTTO>",
        ),
        (
            "xml-card.qfx",
            CARD_SCOPE,
            b"<TRNTYPE>DEBIT",
            b"<CCACCTTO><ACCTID>00000999</ACCTID><ACCTKEY>77</ACCTKEY></CCACCTTO>",
        ),
    ],
)
def test_transfer_recipient_is_not_source_evidence(
    read_source, fixture, binding, transaction_type, recipient
):
    source = read_source(
        fixture,
        lambda payload: payload.replace(transaction_type, b"<TRNTYPE>XFER").replace(
            b"</STMTTRN>", recipient + b"</STMTTRN>"
        ),
    )
    assert source["account_evidence_status"] == "observed"
    assert source["account_evidence"] == binding
    match = resolve_account(
        source["account_evidence"], [AccountBinding(binding, "source")]
    )
    assert match.sure_account_id == "source"
    wrong = replace(binding, account_id="00000999")
    assert (
        resolve_account(
            source["account_evidence"], [AccountBinding(wrong, "recipient")]
        ).reason
        is AccountResolutionReason.NO_MAPPING
    )


@pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")
@pytest.mark.parametrize(
    ("fixture", "marker", "identity"),
    [
        ("legacy-bank.qfx", b"</BANKACCTFROM>", b"<ACCTID>00000999\n"),
        (
            "xml-card.qfx",
            b"</CCACCTFROM>",
            b"<CCACCTTO><ACCTID>00000999</ACCTID></CCACCTTO>",
        ),
        (
            "xml-card.qfx",
            b"</BANKTRANLIST>",
            b"<CCACCTTO><ACCTID>00000999</ACCTID></CCACCTTO>",
        ),
        ("xml-card.qfx", b"</STMTTRN>", b"<ACCTID>00000999</ACCTID>"),
    ],
)
def test_recipient_exception_does_not_accept_stray_identity(
    read_source, fixture, marker, identity
):
    def configure(payload):
        # Insert inside a transaction or list (before its close), otherwise
        # after the account aggregate so the field is directly in STMTRS.
        if marker in (b"</STMTTRN>", b"</BANKTRANLIST>"):
            return payload.replace(marker, identity + marker)
        return payload.replace(marker, marker + identity)

    source = read_source(fixture, configure)
    assert source["account_evidence_status"] == "ambiguous"
    assert source["account_evidence"] is None
