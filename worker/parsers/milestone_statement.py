"""Private, single-inbox normalization for the opt-in milestone worker."""

import os
import re
import stat
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile

from ofxparse import OfxParserException

from core.csv_profiles import CsvImportError, CsvProfile, parse_csv
from core.money import AmountError, validate_sure_amount
from core.services.account_resolver import (
    AccountBinding,
    AccountResolutionReason,
    SourceAccount,
    resolve_account,
)
from core.services.local_reconciliation import ImportEvidence
from core.services.provenance import account_key, sha256_bytes
from core.services.reconciliation import Fingerprint, Observation
from worker.parsers.ofx_account import AccountEvidenceStatus
from worker.parsers.ofx_parser import OfxParser
from worker.parsers.parser import OFX_SUFFIXES

MAX_STATEMENT_BYTES = 16 * 1024 * 1024
_CURRENCY = re.compile(r"[A-Z]{3}")
# The reader flattens rows and cannot expose a second empty statement. The
# supported file encodings are ASCII-compatible; conservatively count statement
# markers before parsing, including markers in otherwise ambiguous input.
_STATEMENT = re.compile(
    rb"<(stmtrs|ccstmtrs|invstmtrs|loansmtrs|amrtsmtrs)(?=[\s/>])", re.I
)
_CURDEF = re.compile(rb"<curdef(?=[\s/>])", re.I)
_UNSUPPORTED_PAYLOAD = re.compile(
    rb"<(?:currency|correctfitid|correctaction|stmttrnp)(?=[\s/>])", re.I
)
_SUPPORTED = frozenset({b"stmtrs", b"ccstmtrs"})


class StatementPreparationError(ValueError):
    """A safe diagnostic with no paths, account evidence, or transaction data."""


@dataclass(frozen=True, slots=True)
class PreparedStatement:
    evidence: ImportEvidence = field(repr=False)
    observations: tuple[Observation, ...] = field(repr=False)
    display: dict[str, str] = field(repr=False)


def _signature(info: os.stat_result):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _read_statement(path: Path) -> bytes:
    try:
        with os.fdopen(
            os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
        ) as source:
            start = os.fstat(source.fileno())
            if not stat.S_ISREG(start.st_mode):
                raise StatementPreparationError("Statement is not a regular file.")
            if not 0 < start.st_size <= MAX_STATEMENT_BYTES:
                raise StatementPreparationError(
                    "Statement is empty or exceeds the size limit."
                )
            content = source.read(MAX_STATEMENT_BYTES + 1)
            if len(content) > MAX_STATEMENT_BYTES:
                raise StatementPreparationError("Statement exceeds the size limit.")
            if (
                len(content) != start.st_size
                or _signature(start) != _signature(os.fstat(source.fileno()))
                or _signature(start) != _signature(path.stat(follow_symlinks=False))
            ):
                raise StatementPreparationError("Statement changed while being read.")
            return content
    except OSError:
        raise StatementPreparationError(
            "Could not read the statement safely."
        ) from None


def _observation(
    row_id: str,
    account: str,
    currency: str,
    posted: date,
    amount,
    description: str,
    stable_ref: str | None = None,
) -> Observation:
    try:
        amount = validate_sure_amount(amount)
    except AmountError:
        raise StatementPreparationError(
            "Statement contains an amount Sure cannot store exactly."
        ) from None
    # Preserve case and interior spacing: content fingerprints should not
    # erase distinctions between real transactions.
    return Observation(
        row_id,
        Fingerprint(account, currency, posted, amount, description.strip()),
        stable_ref,
    )


def _csv_rows(path: Path, profile: CsvProfile, account: str):
    try:
        rows = parse_csv(path, [profile], profile_name=profile.name)
    except CsvImportError:
        raise StatementPreparationError(
            "CSV does not match its configured profile."
        ) from None
    observations = tuple(
        _observation(
            f"csv:{row.source_line}",
            account,
            row.currency,
            row.posting_date,
            row.amount,
            row.description,
        )
        for row in rows
    )
    # A profile's optional generic reference (e.g. a check number) is not a
    # validated and account-scoped bank transaction ID.
    display = {
        f"csv:{row.source_line}": row.description.strip() or "Transaction"
        for row in rows
    }
    return observations, display, None, None


def _mapped_account_matches(observed: SourceAccount, expected: SourceAccount) -> bool:
    # Here an operator explicitly selected the saved mapping. Compare the
    # actual ACCTID; never guess a bank ID from FI tags or a display name.
    if not expected.account_id or observed.account_id != expected.account_id:
        return False
    if observed.account_kind == "credit_card":
        return not expected.bank_id and observed.bank_id is None
    return (
        observed.account_kind == "bank"
        and bool(expected.bank_id)
        and observed.bank_id == expected.bank_id
    )


def _ofx_rows(
    path: Path, binding: AccountBinding, account: str, *, mapped_upload=False
):
    try:
        rows = OfxParser().parse(path)
    except (
        OfxParserException,
        ValueError,
        TypeError,
        IndexError,
        AttributeError,
        OSError,
        ArithmeticError,
    ):
        raise StatementPreparationError(
            "Unable to parse the OFX statement safely."
        ) from None
    observations = []
    display = {}
    source_account, interval = None, (None, None)
    stable_refs: set[str] = set()
    for row in rows:
        source = row["source"]
        observed = source["account_evidence"]
        if (
            source["statement_number"] != 1
            or source["account_evidence_status"] != AccountEvidenceStatus.OBSERVED
            or not isinstance(observed, SourceAccount)
        ):
            raise StatementPreparationError(
                "Statement account evidence is missing or ambiguous."
            )
        if mapped_upload:
            matches = _mapped_account_matches(observed, binding.source)
        else:
            resolution = resolve_account(observed, [binding])
            matches = (
                resolution.reason == AccountResolutionReason.MATCHED
                and resolution.sure_account_id == binding.sure_account_id
            )
        if not matches or (source_account is not None and observed != source_account):
            raise StatementPreparationError(
                "Statement does not match the verified inbox account."
            )
        source_account = observed
        row_interval = source["statement_start_on"], source["statement_end_on"]
        if observations and row_interval != interval:
            raise StatementPreparationError(
                "Statement coverage evidence disagrees across rows."
            )
        interval = row_interval
        ref = source["fitid"]
        if (
            source["fitid_status"] != "unique"
            or not isinstance(ref, str)
            or not ref.strip()
            or ref in stable_refs
        ):
            # The planner would interpret a missing reference as content-only.
            # Do not downgrade conflicting, repeated or placeholder refs to that.
            raise StatementPreparationError(
                "Statement contains unusable bank transaction references."
            )
        stable_refs.add(ref)
        row_id = f"ofx:1:{source['row_number']}"
        if (
            row_id in display
            or type(source["row_number"]) is not int
            or source["row_number"] < 1
        ):
            raise StatementPreparationError("Statement row positions are invalid.")
        name = (source["raw_payee"] or "").strip() or (source["raw_memo"] or "").strip()
        observations.append(
            _observation(
                row_id,
                account,
                source["currency"],
                source["statement_posted_on"],
                row["amount"],
                name,
                ref,
            )
        )
        display[row_id] = name or "Transaction"
    return tuple(observations), display, *interval


def prepare_statement(
    path: str | Path,
    *,
    account_id: int,
    binding: AccountBinding,
    csv_profile: CsvProfile | None = None,
    complete_ofx: bool = False,
    mapped_upload: bool = False,
) -> PreparedStatement:
    """Normalize bytes from a trusted inbox, with no database or network I/O.

    Caller responsibilities: verify the mapping still connects the local
    account to the configured Sure target; use a dedicated CSV inbox with
    operator-selected profile and confirmed source account. Enable complete
    OFX only for a trusted source, never inferred from transaction extrema.
    """
    if (
        type(account_id) is not int
        or account_id < 1
        or not isinstance(binding, AccountBinding)
        or not isinstance(binding.sure_account_id, str)
        or not binding.sure_account_id.strip()
        or type(complete_ofx) is not bool
    ):
        raise StatementPreparationError(
            "A verified inbox account configuration is required."
        )
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix not in OFX_SUFFIXES and suffix != ".csv":
        raise StatementPreparationError("Unsupported statement format.")
    if mapped_upload and suffix not in OFX_SUFFIXES:
        raise StatementPreparationError("Saved account uploads require OFX or QFX.")
    if suffix == ".csv" and not isinstance(csv_profile, CsvProfile):
        raise StatementPreparationError("CSV requires an explicit inbox profile.")
    if suffix in OFX_SUFFIXES and csv_profile is not None:
        raise StatementPreparationError("A CSV route cannot import OFX or QFX.")
    raw = _read_statement(path)
    if suffix in OFX_SUFFIXES:
        tags = _STATEMENT.findall(raw)
        if len(tags) != 1 or tags[0].lower() not in _SUPPORTED:
            raise StatementPreparationError(
                "Expected exactly one bank or card statement."
            )
        if len(_CURDEF.findall(raw)) != 1 or _UNSUPPORTED_PAYLOAD.search(raw):
            # Per-row CURRENCY is not yet converted to CURDEF; corrections
            # and pending rows also cannot be treated as ordinary postings.
            raise StatementPreparationError(
                "Unsupported OFX currency, correction, or pending evidence."
            )

    # Both existing parsers take paths. Stage a private copy so they consume
    # exactly the bytes hashed below even if the inbox entry is replaced.
    try:
        with NamedTemporaryFile(prefix="sure-statement-", suffix=suffix) as snapshot:
            snapshot.write(raw)
            snapshot.flush()
            account = account_key(account_id)
            if suffix == ".csv":
                observations, display, start, end = _csv_rows(
                    Path(snapshot.name), csv_profile, account
                )
            else:
                observations, display, start, end = _ofx_rows(
                    Path(snapshot.name), binding, account, mapped_upload=mapped_upload
                )
    except (OSError, TypeError, ValueError) as error:
        if isinstance(error, StatementPreparationError):
            raise
        raise StatementPreparationError("Invalid statement observation.") from None

    if not observations:
        raise StatementPreparationError("Statement contains no transactions.")
    currencies = {row.fingerprint.currency for row in observations}
    if len(currencies) != 1:
        raise StatementPreparationError("Statement must contain one currency.")
    currency = next(iter(currencies))
    if (
        not isinstance(currency, str)
        or not _CURRENCY.fullmatch(currency)
        or any(type(row.fingerprint.posted_on) is not date for row in observations)
    ):
        raise StatementPreparationError(
            "Statement currency or posting dates are invalid."
        )

    if start is not None and end is not None and start > end:
        raise StatementPreparationError("Statement declares a reversed coverage range.")
    complete = suffix in OFX_SUFFIXES and complete_ofx
    if complete and (
        start is None
        or end is None
        or any(not start <= row.fingerprint.posted_on <= end for row in observations)
    ):
        raise StatementPreparationError("Statement is missing valid declared coverage.")
    profile = csv_profile if suffix == ".csv" else None
    evidence = ImportEvidence(
        account_id=account_id,
        file_sha256=sha256_bytes(raw),
        source_format="csv" if profile else "ofx",
        profile_name=profile.name if profile else None,
        profile_version=profile.version if profile else None,
        currency=currency,
        coverage_start=start,
        coverage_end=end,
        coverage_complete=complete,
    )
    return PreparedStatement(evidence, observations, display)
