"""Source account evidence from ofxparse's already parsed statement tree."""

from enum import StrEnum

from bs4 import Tag

from core.services.account_resolver import SourceAccount

# OFX 2.2, sections 11.3.1 and 11.3.2.
_BANK_TYPES = frozenset({"CHECKING", "SAVINGS", "MONEYMRKT", "CREDITLINE", "CD"})
_AGGREGATES = ("bankacctfrom", "ccacctfrom")
_RECIPIENT_AGGREGATES = ("bankacctto", "ccacctto")
_ID_FIELDS = ("acctid", "bankid", "accttype", "branchid", "acctkey")


class AccountEvidenceStatus(StrEnum):
    OBSERVED = "observed"
    MISSING = "missing"
    AMBIGUOUS = "ambiguous"


class _AmbiguousEvidence(ValueError):
    """Contradictory or noncanonical tags are not safe account evidence."""


def _leaf(parent: Tag, name: str) -> str | None:
    matches = parent.find_all(name)
    if not matches:
        return None
    tag = matches[0]
    if len(matches) != 1 or tag.parent is not parent or tag.find() is not None:
        raise _AmbiguousEvidence
    # As in ofxparse, remove surrounding OFX field whitespace only.
    return tag.get_text().strip() or None


def _institution(statement: Tag) -> tuple[str | None, str | None]:
    root = statement.find_parent("ofx")
    if root is None:
        raise _AmbiguousEvidence
    fis = root.find_all("fi")
    if not fis:
        return None, None

    # ofxparse uses the first FI anywhere in the document. Routing evidence
    # must instead belong to a unique FI in the root sign-on response.
    signon_messages = root.find_all("signonmsgsrsv1", recursive=False)
    if len(fis) != 1 or len(signon_messages) != 1:
        raise _AmbiguousEvidence
    signons = signon_messages[0].find_all("sonrs", recursive=False)
    if len(signons) != 1 or fis[0].parent is not signons[0]:
        raise _AmbiguousEvidence
    return _leaf(fis[0], "org"), _leaf(fis[0], "fid")


def _is_transaction_recipient(field: Tag, statement: Tag) -> bool:
    """A destination is not source evidence, but only in its OFX transaction."""
    recipient = field.parent
    if recipient is None or recipient.name not in _RECIPIENT_AGGREGATES:
        return False
    transaction = recipient.parent
    if transaction is None or transaction.name != "stmttrn":
        return False
    transactions = transaction.parent
    return (
        transactions is not None
        and transactions.name == "banktranlist"
        and transactions.parent is statement
    )


def statement_account_evidence(
    statement: Tag,
) -> tuple[AccountEvidenceStatus, SourceAccount | None]:
    """Extract only fields belonging to a unique, correctly scoped aggregate."""
    aggregates = statement.find_all(_AGGREGATES)
    if not aggregates:
        return AccountEvidenceStatus.MISSING, None

    aggregate = aggregates[0]
    if len(aggregates) != 1 or aggregate.parent is not statement:
        return AccountEvidenceStatus.AMBIGUOUS, None

    if (statement.name, aggregate.name) == ("stmtrs", "bankacctfrom"):
        kind = "bank"
    elif (statement.name, aggregate.name) == ("ccstmtrs", "ccacctfrom"):
        kind = "credit_card"
    else:
        return AccountEvidenceStatus.AMBIGUOUS, None

    try:
        # Transfer recipients under STMTTRN are a different account, not
        # source evidence. Other off-aggregate identity fields remain unsafe.
        if any(
            tag.parent is not aggregate
            and not _is_transaction_recipient(tag, statement)
            for tag in statement.find_all(_ID_FIELDS)
        ):
            raise _AmbiguousEvidence
        if kind == "credit_card" and aggregate.find(("bankid", "accttype", "branchid")):
            raise _AmbiguousEvidence
        account_type = _leaf(aggregate, "accttype")
        if account_type is not None and account_type not in _BANK_TYPES:
            raise _AmbiguousEvidence
        org, fid = _institution(statement)
        evidence = SourceAccount(
            account_id=_leaf(aggregate, "acctid"),
            bank_id=_leaf(aggregate, "bankid"),
            institution_org=org,
            institution_fid=fid,
            account_kind=kind,
            account_type=account_type,
            branch_id=_leaf(aggregate, "branchid"),
            account_key=_leaf(aggregate, "acctkey"),
        )
    except _AmbiguousEvidence:
        return AccountEvidenceStatus.AMBIGUOUS, None
    return AccountEvidenceStatus.OBSERVED, evidence
