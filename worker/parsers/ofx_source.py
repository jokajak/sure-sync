from collections import defaultdict
from datetime import date, datetime

from bs4 import Tag
from ofxparse import OfxParser as LibraryOfxParser
from parsers.ofx_account import AccountEvidenceStatus, statement_account_evidence

# Do not infer a placeholder from ID length, punctuation, or repetition alone.
FITID_PLACEHOLDERS = frozenset({"", "0", "none", "null", "n/a"})


class OfxStatementReader(LibraryOfxParser):
    @classmethod
    def parseStmtrs(cls, stmtrs_list, accountType):  # ofxparse override
        accounts = super().parseStmtrs(stmtrs_list, accountType)
        for account, statement in zip(accounts, stmtrs_list, strict=True):
            account.qualified_evidence = statement_account_evidence(statement)
        return accounts

    @classmethod
    def parseTransaction(cls, element):  # ofxparse override
        # ofxparse 0.21 requires FITID to parse a bank/card row. Allow an
        # absent FITID without relaxing validation of any other field.
        tags = element.find_all("fitid")
        if len(tags) > 1:
            # Multiple tags in a row are ambiguous. Preserve raw evidence,
            # but never promote one of them to our account-scoped reference.
            raw_ids = tuple(tag.get_text(strip=True) for tag in tags)
        else:
            raw_ids = ()

        tag = tags[0] if tags else None
        if tag is None or not tag.get_text(strip=True):
            raw_fitid = None if tag is None else tag.get_text(strip=True)
            temporary_tag = Tag(name="fitid")
            temporary_tag.string = "0"
            if tag is None:
                element.append(temporary_tag)
            else:
                tag.replace_with(temporary_tag)
            try:
                transaction = super().parseTransaction(element)
            finally:
                if tag is None:
                    temporary_tag.extract()
                else:
                    temporary_tag.replace_with(tag)
            transaction.id = raw_fitid
        else:
            transaction = super().parseTransaction(element)

        transaction.ambiguous_fitids = raw_ids
        return transaction


def _calendar_date(value):
    if isinstance(value, datetime):
        return value.date()
    return value if type(value) is date else None


def source_metadata(account, transaction, statement_number, row_number, signon):
    statement = account.statement
    institution = getattr(account, "institution", None)
    raw_fitid = transaction.id
    ambiguous_fitids = getattr(transaction, "ambiguous_fitids", ())
    candidate = raw_fitid.strip() if raw_fitid else ""
    if ambiguous_fitids:
        status, candidate = "conflicting", None
    elif raw_fitid is None:
        status, candidate = "missing", None
    elif candidate.casefold() in FITID_PLACEHOLDERS:
        status, candidate = "placeholder", None
    else:
        status = "unique"

    # Source evidence can contain financial details. Never log it or pass
    # it to Sure; persistence requires a separately reviewed private schema.
    account_status, account_evidence = getattr(
        account, "qualified_evidence", (AccountEvidenceStatus.MISSING, None)
    )
    return {
        "account_evidence_status": account_status,
        "account_evidence": account_evidence,
        "statement_number": statement_number,
        "row_number": row_number,
        "institution_org": getattr(institution, "organization", None) or None,
        "institution_fid": getattr(institution, "fid", None) or None,
        "intu_bid": getattr(signon, "intu_bid", None) or None,
        "bank_id": account.routing_number or None,
        "account_id": account.account_id or None,
        "currency": (getattr(statement, "currency", "") or "").upper() or None,
        "posted_at": transaction.date,
        "posted_on": _calendar_date(transaction.date),
        "user_at": getattr(transaction, "user_date", None),
        "raw_memo": transaction.memo,
        "raw_payee": getattr(transaction, "payee", None),
        "declared_start": getattr(statement, "start_date", None) or None,
        "declared_end": getattr(statement, "end_date", None) or None,
        "declared_start_on": _calendar_date(getattr(statement, "start_date", None)),
        "declared_end_on": _calendar_date(getattr(statement, "end_date", None)),
        "ledger_balance": getattr(statement, "balance", None),
        "ledger_balance_at": getattr(statement, "balance_date", None),
        "ledger_balance_on": _calendar_date(getattr(statement, "balance_date", None)),
        "raw_fitid": raw_fitid,
        "ambiguous_fitids": ambiguous_fitids,
        "fitid": candidate,
        "fitid_status": status,
    }


def flag_duplicate_references(rows):
    groups = defaultdict(list)
    for row in rows:
        source = row["source"]
        if source["fitid"] is None:
            continue

        institution = (
            source["bank_id"],
            source["institution_org"],
            source["institution_fid"],
            source["intu_bid"],
        )
        # If account ownership cannot be scoped across statements, only
        # report repetitions within the same statement. Never drop rows.
        if not any(institution) or source["account_id"] is None:
            scope = ("statement", source["statement_number"])
        else:
            scope = ("account", institution, source["account_id"])

        groups[scope, source["currency"], source["fitid"]].append(row)

    for group in groups.values():
        if len(group) == 1:
            continue
        matching_fields = ("date", "amount", "type", "description", "payee")
        signatures = {
            (tuple(row[key] for key in matching_fields), row["source"]["user_at"])
            for row in group
        }
        status = "repeated" if len(signatures) == 1 else "conflicting"
        for row in group:
            row["source"]["fitid"] = None
            row["source"]["fitid_status"] = status
