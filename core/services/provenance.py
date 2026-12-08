"""Persist import provenance, canonical identities and delivery state.

Every public function takes an ``Engine`` and runs as exactly one database
transaction: it either commits completely or leaves nothing behind, so a
crash between calls always leaves a consistent state. Nothing here performs
network I/O, and nothing is wired into the worker, web or CLI yet.

Import idempotency
------------------
An import is one statement for one mapped account, identified by
``(account_id, file_sha256)``. Re-recording the same bytes for the same
account returns the **existing** row (``created=False``) and increments its
``attempt_count``; it never creates a second import row. A completed import
(``succeeded``/``partial``) is returned unchanged apart from that counter,
and mismatched metadata for it raises ``ImportConflictError``. A ``pending``
or ``failed`` import holds no observations (``apply_plan`` is atomic), so
its metadata is refreshed and a failed one is reopened as ``pending``.

Every write to an existing import is one database-side compare-and-set on
the ``(outcome, evidence_generation)`` that was read, with counters
incremented in SQL. If another writer got there first, nothing is written and
the row is read again and the decision recomputed (a few tries, then
``ProvenanceError``). This holds on SQLite too, where ``SELECT ... FOR
UPDATE`` locks nothing and a plain ``SELECT`` starts no transaction: a refresh
can never reuse a generation for different evidence, and never reopens or
changes an import that was completed after it was read.

Stale plans
-----------
A plan is only valid for the evidence it was computed from. Two inputs can
change between planning and applying, and ``apply_plan`` re-checks both in
the same transaction that writes, before any write:

* the import's planning evidence (format, profile, currency, coverage):
  ``record_import`` bumps ``evidence_generation`` whenever it changes them,
  and ``apply_plan`` claims the import with a compare-and-set on
  ``(id, outcome='pending', evidence_generation)``;
* the account's canonical history (in the import's currency, when it
  declares one): canonicals are never deleted or updated, so the number of
  canonicals in that scope identifies the history exactly. ``apply_plan`` locks the account row (serializing applies for one
  account) and compares that count with ``history_count``, the length of the
  ``canonical_history`` the plan used. Linking a MATCH adds no canonical and
  does not change planner input.

Either mismatch raises ``StalePlanError`` and nothing is written; read the
inputs again (``planning_inputs``), plan again and apply the new plan. If
another caller completed the import under the same evidence generation,
``apply_plan`` raises ``ImportCompletedConcurrentlyError`` without writing.

Delivery state machine
----------------------
::

    (none)    --begin_delivery-->  pending
    failed    --begin_delivery-->  pending      (retry; attempts + 1)
    pending   --mark_delivered-->  succeeded    (terminal)
    pending   --mark_failed----->  failed
    pending   --mark_ambiguous-->  ambiguous
    ambiguous --mark_delivered-->  succeeded    (lookup found the remote row)
    ambiguous --mark_failed----->  failed       (lookup proved it absent)

``begin_delivery`` commits the pending intent before any network call. Every
other transition is a compare-and-set on ``(state, attempts)``; anything else
raises ``IllegalDeliveryTransition``. After a crash, a ``pending`` row means
"a request may have been sent": recover it with ``mark_ambiguous`` and
resolve that by looking the transaction up in Sure by its ``external_id``.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from sqlalchemy import func, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from core.helpers.clock import utc_now
from core.helpers.errors import is_safe_error_code
from core.models.account import Account
from core.models.provenance import (
    CanonicalTransaction,
    Delivery,
    DeliveryErrorCode,
    DeliveryState,
    ImportErrorCode,
    ImportObservation,
    ImportOutcome,
    StatementImport,
)
from core.money import parse_decimal, to_api_string
from core.services.reconciliation import (
    Canonical,
    CompleteCoverage,
    Fingerprint,
    Observation,
    Outcome,
    Plan,
    Reason,
)

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_FORMAT_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,15}")
_PROFILE_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_CURRENCY_RE = re.compile(r"[A-Z]{3}")
_FITID_STATUSES = frozenset(
    {"unique", "missing", "placeholder", "repeated", "conflicting"}
)
_REMOTE_ID_MAX = 255

# Normalized, non-sensitive row metadata that may be stored. Everything else a
# caller passes (raw payee/memo, account and institution identifiers, ledger
# balances, file names) is dropped before it reaches the database.
SAFE_METADATA_KEYS = frozenset(
    {"statement_number", "row_number", "source_line", "fitid_status", "user_on"}
)

_COMPLETED = (ImportOutcome.SUCCEEDED.value, ImportOutcome.PARTIAL.value)
_RECORD_TRIES = 4


class ProvenanceError(ValueError):
    """Invalid provenance input or a state that rules out the operation."""


class ImportConflictError(ProvenanceError):
    """The same bytes were already imported for the account differently."""


class ImportCompletedConcurrentlyError(ImportConflictError):
    """The import was completed by another caller after this one planned."""


class StalePlanError(ProvenanceError):
    """The plan was made from evidence or history that has since changed."""


class OutOfScopeError(ProvenanceError):
    """A decision names a canonical outside the import's account or currency."""


@dataclass(frozen=True, slots=True)
class PlanningInputs:
    """Everything the planner needs for one import, read in one statement each.

    Pass ``evidence_generation`` and ``history_count`` back to ``apply_plan``.
    """

    import_id: int
    evidence_generation: int
    coverage: tuple[CompleteCoverage, ...]
    history: tuple[Canonical, ...]

    @property
    def history_count(self) -> int:
        return len(self.history)


class IllegalDeliveryTransition(ProvenanceError):
    """The delivery is not in a state that allows the requested transition."""


@dataclass(frozen=True, slots=True)
class ApplyResult:
    import_id: int
    outcome: ImportOutcome
    # row_id -> canonical UUID for NEW and MATCH rows; REVIEW rows are absent.
    canonical_ids: Mapping[str, str]
    created: tuple[str, ...]


def sha256_bytes(data: bytes) -> str:
    """Hex SHA-256 of a statement's bytes (the import's file identity)."""
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | Path) -> str:
    """Hex SHA-256 of a file's bytes. The path is read, never stored."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def account_key(account_id: int) -> str:
    """The planner's ``Fingerprint.account`` for a mapped local account."""
    return str(account_id)


def _session(engine: Engine) -> Session:
    return Session(engine, expire_on_commit=False)


# --------------------------------------------------------------------- imports


def _validate_import_fields(
    file_sha256, source_format, profile_name, profile_version, currency
) -> None:
    if not isinstance(file_sha256, str) or not _SHA256_RE.fullmatch(file_sha256):
        raise ProvenanceError("file_sha256 must be 64 lowercase hex digits")
    if not isinstance(source_format, str) or not _FORMAT_RE.fullmatch(source_format):
        raise ProvenanceError("source_format must be a short lowercase ID")
    if profile_name is not None and not (
        isinstance(profile_name, str) and _PROFILE_RE.fullmatch(profile_name)
    ):
        raise ProvenanceError("profile_name must be a lowercase ID")
    if profile_version is not None and (
        type(profile_version) is not int or profile_version < 1
    ):
        raise ProvenanceError("profile_version must be a positive integer")
    if currency is not None and not (
        isinstance(currency, str) and _CURRENCY_RE.fullmatch(currency)
    ):
        raise ProvenanceError("currency must be a three-letter uppercase code")


def record_import(
    engine: Engine,
    *,
    account_id: int,
    file_sha256: str,
    source_format: str,
    profile_name: str | None = None,
    profile_version: int | None = None,
    currency: str | None = None,
    coverage_start: date | None = None,
    coverage_end: date | None = None,
    coverage_complete: bool = False,
) -> tuple[StatementImport, bool]:
    """Record (or find) the import of one statement; return ``(row, created)``.

    Idempotent per ``(account_id, file_sha256)``; see the module docstring.
    ``coverage_complete`` is the caller's assertion that the statement lists
    every transaction between the declared dates. Declared dates alone are not
    that proof (see docs/ofx-source-metadata.md in #36).
    """
    _validate_import_fields(
        file_sha256, source_format, profile_name, profile_version, currency
    )
    for value in (coverage_start, coverage_end):
        if value is not None and type(value) is not date:
            raise ProvenanceError("coverage dates must be dates")
    if coverage_complete and (coverage_start is None or coverage_end is None):
        raise ProvenanceError("complete coverage needs a start and end date")
    if coverage_start and coverage_end and coverage_start > coverage_end:
        raise ProvenanceError("coverage start must be on or before end")

    fields = {
        "source_format": source_format,
        "profile_name": profile_name,
        "profile_version": profile_version,
        "currency": currency,
        "coverage_start": coverage_start,
        "coverage_end": coverage_end,
        "coverage_complete": bool(coverage_complete),
    }

    # A few tries: a concurrent caller may insert the same key between our
    # lookup and insert (the unique constraint turns that into a lookup), or
    # change the row between our read and our compare-and-set update.
    for _ in range(_RECORD_TRIES):
        with _session(engine) as session:
            try:
                with session.begin():
                    existing = session.exec(
                        select(StatementImport)
                        .where(StatementImport.account_id == account_id)
                        .where(StatementImport.file_sha256 == file_sha256)
                        .with_for_update()
                    ).first()
                    now = utc_now()
                    if existing is None:
                        record = StatementImport(
                            account_id=account_id,
                            file_sha256=file_sha256,
                            outcome=ImportOutcome.PENDING.value,
                            attempt_count=1,
                            evidence_generation=1,
                            created_at=now,
                            updated_at=now,
                            **fields,
                        )
                        session.add(record)
                        session.flush()
                        return record, True

                    read_outcome = existing.outcome
                    read_generation = existing.evidence_generation
                    values = _refresh_values(existing, fields)
                    # Database-side compare-and-set: the write only lands on
                    # the exact state that was read (no ORM-computed values).
                    result = session.exec(
                        update(StatementImport)
                        .where(StatementImport.id == existing.id)
                        .where(StatementImport.outcome == read_outcome)
                        .where(StatementImport.evidence_generation == read_generation)
                        .values(
                            attempt_count=StatementImport.attempt_count + 1,
                            updated_at=now,
                            **values,
                        )
                        .execution_options(synchronize_session=False)
                    )
                    if result.rowcount == 1:
                        session.expire_all()
                        return session.get(StatementImport, existing.id), False
            except IntegrityError:
                pass
        # Lost a race: nothing was written; read the new state and recompute.
    raise ProvenanceError("could not record the import: concurrent changes")


def _refresh_values(existing: StatementImport, fields: dict) -> dict:
    """Column updates for re-recording ``existing``, from the state just read.

    A completed import is never changed (beyond the attempt counter) and
    conflicting metadata for it raises. A pending or failed import takes the
    new metadata, returns to ``pending``, and gets a new evidence generation
    if any planning evidence changed.
    """
    changed = any(getattr(existing, k) != v for k, v in fields.items())
    if existing.outcome in _COMPLETED:
        if changed:
            raise ImportConflictError(
                "these bytes were already imported for this "
                "account with different metadata"
            )
        return {}
    return {
        **fields,
        "outcome": ImportOutcome.PENDING.value,
        "error_code": None,
        "completed_at": None,
        # Any plan made from the old evidence is now stale.
        "evidence_generation": StatementImport.evidence_generation + int(changed),
    }


def get_import(engine: Engine, import_id: int) -> StatementImport | None:
    with _session(engine) as session:
        return session.get(StatementImport, import_id)


def fail_import(
    engine: Engine,
    import_id: int,
    code: ImportErrorCode | str,
    *,
    evidence_generation: int | None = None,
) -> None:
    """Mark a pending import failed with a fixed error code (never free text).

    A single database-side compare-and-set on ``outcome = 'pending'`` (and on
    ``evidence_generation`` when given, so a failure found under old evidence
    cannot fail a refreshed import). A completed import is never changed.
    """
    try:
        code = ImportErrorCode(code)
    except ValueError:
        raise ProvenanceError("unknown import error code") from None
    if evidence_generation is not None and type(evidence_generation) is not int:
        raise ProvenanceError("evidence_generation must be an integer")
    with _session(engine) as session, session.begin():
        now = utc_now()
        statement = (
            update(StatementImport)
            .where(StatementImport.id == import_id)
            .where(StatementImport.outcome == ImportOutcome.PENDING.value)
        )
        if evidence_generation is not None:
            statement = statement.where(
                StatementImport.evidence_generation == evidence_generation
            )
        result = session.exec(
            statement.values(
                outcome=ImportOutcome.FAILED.value,
                error_code=code.value,
                updated_at=now,
                completed_at=now,
            )
        )
        if result.rowcount != 1:
            raise ProvenanceError("only a pending import can be marked failed")


def record_delivery_result(engine: Engine, import_id: int, code: str | None) -> None:
    """Record the delivery phase's fixed result code (``None`` clears it).

    Never touches ``outcome``/``error_code`` (local reconciliation, replay).
    """
    if code is not None and not is_safe_error_code(code):
        raise ProvenanceError("unknown delivery result code")
    with _session(engine) as session, session.begin():
        session.exec(
            update(StatementImport)
            .where(StatementImport.id == import_id)
            .values(delivery_error_code=code, updated_at=utc_now())
        )


def import_coverage(record: StatementImport) -> CompleteCoverage | None:
    """The planner's complete-coverage interval for an import, if declared."""
    if not (record.coverage_complete and record.currency):
        return None
    return CompleteCoverage(
        account=account_key(record.account_id),
        currency=record.currency,
        start=record.coverage_start,
        end=record.coverage_end,
    )


# ------------------------------------------------------------ observations


def _safe_metadata(raw: Mapping | None) -> dict | None:
    if not raw:
        return None
    kept = {}
    for key in SAFE_METADATA_KEYS & set(raw):
        value = raw[key]
        if value is None:
            continue
        if key == "fitid_status":
            if value not in _FITID_STATUSES:
                raise ProvenanceError("unknown fitid_status")
        elif key == "user_on":
            if type(value) is not date:
                raise ProvenanceError("user_on must be a date")
            value = value.isoformat()
        elif type(value) is not int or value < 0:
            raise ProvenanceError(f"{key} must be a non-negative integer")
        kept[key] = value
    return dict(sorted(kept.items())) or None


def _check_fingerprint(fingerprint: Fingerprint, record: StatementImport) -> None:
    if fingerprint.account != account_key(record.account_id):
        raise ProvenanceError("observation belongs to a different account")
    if not _CURRENCY_RE.fullmatch(fingerprint.currency or ""):
        raise ProvenanceError("observation currency must be a three-letter code")
    if record.currency is not None and fingerprint.currency != record.currency:
        raise OutOfScopeError("observation currency differs from the statement")
    if type(fingerprint.posted_on) is not date:
        raise ProvenanceError("observation posted_on must be a date")
    if not isinstance(fingerprint.description_key, str):
        raise ProvenanceError("observation description_key must be text")


def planning_inputs(engine: Engine, import_id: int) -> PlanningInputs:
    """Read the coverage, history and generation a plan for an import needs."""
    record = get_import(engine, import_id)
    if record is None:
        raise ProvenanceError("unknown import")
    coverage = import_coverage(record)
    return PlanningInputs(
        import_id=record.id,
        evidence_generation=record.evidence_generation,
        coverage=(coverage,) if coverage else (),
        history=canonical_history(engine, record.account_id, record.currency),
    )


def _check_scope(session, record, observations, decisions) -> None:
    """Every MATCH target and REVIEW candidate must be in the row's scope.

    Scope is the import's account and the row's currency (which equals the
    import's currency whenever the import declares one).
    """
    wanted = {
        canonical_id
        for decision in decisions
        if Outcome(decision.outcome) != Outcome.NEW
        for canonical_id in decision.canonical_ids
    }
    if not wanted:
        return
    found = {
        canonical_id: (account_id, currency)
        for canonical_id, account_id, currency in session.exec(
            select(
                CanonicalTransaction.canonical_id,
                CanonicalTransaction.account_id,
                CanonicalTransaction.currency,
            ).where(CanonicalTransaction.canonical_id.in_(wanted))
        ).all()
    }
    for row, decision in zip(observations, decisions, strict=True):
        for canonical_id in decision.canonical_ids:
            scope = found.get(canonical_id)
            if scope is None:
                raise OutOfScopeError("a decision names an unknown canonical")
            if scope[0] != record.account_id:
                raise OutOfScopeError("a decision names a canonical of another account")
            if scope[1] != row.fingerprint.currency:
                raise OutOfScopeError(
                    "a decision names a canonical in another currency"
                )


def apply_plan(
    engine: Engine,
    import_id: int,
    observations: Sequence[Observation],
    plan: Plan,
    *,
    evidence_generation: int,
    history_count: int,
    source_metadata: Mapping[str, Mapping] | None = None,
) -> ApplyResult:
    """Store a pending import's observations and decisions in one transaction.

    NEW rows get a fresh canonical UUID, MATCH rows are linked to their
    existing canonical, REVIEW rows are stored unlinked with their reason and
    candidate IDs. Every MATCH target and REVIEW candidate must exist and
    belong to the import's account and the row's currency. The import becomes
    ``succeeded``, or ``partial`` when any row is in review.

    ``evidence_generation`` and ``history_count`` describe the inputs the plan
    was computed from (see ``planning_inputs``); if either no longer matches,
    ``StalePlanError`` is raised. If another caller completed the import under
    the same evidence generation, ``ImportCompletedConcurrentlyError`` is
    raised. A failed import is not a completion. Errors roll back this call's
    writes without altering changes already committed by other callers.

    ``source_metadata`` maps row IDs to extra fields; only
    ``SAFE_METADATA_KEYS`` are kept.
    """
    observations = tuple(observations)
    decisions = plan.decisions
    if len(decisions) != len(observations) or any(
        d.row_id != o.row_id for d, o in zip(decisions, observations, strict=True)
    ):
        raise ProvenanceError("plan decisions must match observations in order")
    if len({o.row_id for o in observations}) != len(observations):
        raise ProvenanceError("observation row IDs must be unique")
    for value in (evidence_generation, history_count):
        if type(value) is not int:
            raise ProvenanceError("plan generation values must be integers")
    for decision in decisions:
        outcome = Outcome(decision.outcome)
        Reason(decision.reason)
        if outcome == Outcome.MATCH and len(decision.canonical_ids) != 1:
            raise ProvenanceError("a MATCH decision links exactly one canonical")
        if outcome == Outcome.NEW and decision.canonical_ids:
            raise ProvenanceError("a NEW decision cannot name canonicals")
    metadata = source_metadata or {}
    final = (
        ImportOutcome.PARTIAL
        if any(Outcome(d.outcome) == Outcome.REVIEW for d in decisions)
        else ImportOutcome.SUCCEEDED
    )

    with _session(engine) as session:
        try:
            with session.begin():
                now = utc_now()
                current = session.get(StatementImport, import_id)
                if current is None:
                    raise ProvenanceError("unknown import")
                # Serialize applies for one account (PostgreSQL row lock;
                # SQLite already allows one writer), so the history count
                # below cannot change before this transaction commits.
                session.exec(
                    select(Account.id)
                    .where(Account.id == current.account_id)
                    .with_for_update()
                ).first()
                # Compare-and-set on the evidence the plan was made from.
                claimed = session.exec(
                    update(StatementImport)
                    .where(StatementImport.id == import_id)
                    .where(StatementImport.outcome == ImportOutcome.PENDING.value)
                    .where(StatementImport.evidence_generation == evidence_generation)
                    .values(outcome=final.value, updated_at=now, completed_at=now)
                    .execution_options(synchronize_session=False)
                )
                if claimed.rowcount != 1:
                    session.expire_all()
                    latest = session.get(StatementImport, import_id)
                    if latest is None:
                        raise ProvenanceError("unknown import")
                    if latest.evidence_generation != evidence_generation:
                        raise StalePlanError(
                            "the import's evidence changed after planning"
                        )
                    if latest.outcome in _COMPLETED:
                        raise ImportCompletedConcurrentlyError(
                            "the import was completed by another caller"
                        )
                    raise ProvenanceError("only a pending import can be applied")
                session.expire_all()
                record = session.get(StatementImport, import_id)
                history_now = session.exec(
                    _history_scope(
                        select(func.count()).select_from(CanonicalTransaction),
                        record.account_id,
                        record.currency,
                    )
                ).one()
                if history_now != history_count:
                    raise StalePlanError(
                        "the account's canonical history changed after planning"
                    )
                for row in observations:
                    _check_fingerprint(row.fingerprint, record)
                _check_scope(session, record, observations, decisions)

                links: dict[str, str] = {}
                created: list[str] = []
                for index, (row, decision) in enumerate(
                    zip(observations, decisions, strict=True)
                ):
                    fp = row.fingerprint
                    amount = to_api_string(fp.amount)
                    outcome = Outcome(decision.outcome)
                    canonical_id = None
                    candidates = None
                    if outcome == Outcome.NEW:
                        canonical_id = str(uuid.uuid4())
                        session.add(
                            CanonicalTransaction(
                                canonical_id=canonical_id,
                                account_id=record.account_id,
                                posted_on=fp.posted_on,
                                amount=amount,
                                currency=fp.currency,
                                description_key=fp.description_key,
                                stable_ref=row.stable_ref,
                                first_import_id=record.id,
                                created_at=now,
                            )
                        )
                        created.append(canonical_id)
                    elif outcome == Outcome.MATCH:
                        canonical_id = decision.canonical_ids[0]
                    else:
                        candidates = sorted(decision.canonical_ids) or None
                    if canonical_id is not None:
                        links[row.row_id] = canonical_id
                    session.add(
                        ImportObservation(
                            import_id=record.id,
                            row_index=index,
                            row_key=row.row_id,
                            posted_on=fp.posted_on,
                            amount=amount,
                            currency=fp.currency,
                            description_key=fp.description_key,
                            stable_ref=row.stable_ref,
                            source_metadata=_safe_metadata(metadata.get(row.row_id)),
                            outcome=outcome.value,
                            reason=Reason(decision.reason).value,
                            canonical_id=canonical_id,
                            candidate_ids=candidates,
                            created_at=now,
                        )
                    )
                # The unit of work inserts canonicals before the observations
                # that reference them (it orders mappers by foreign key).
                session.flush()
        except IntegrityError:
            raise ProvenanceError(
                "the plan violates a provenance constraint "
                "(e.g. two rows linked to one canonical)"
            ) from None

    return ApplyResult(
        import_id=import_id,
        outcome=final,
        canonical_ids=links,
        created=tuple(created),
    )


def observations_for_import(engine: Engine, import_id: int) -> list[ImportObservation]:
    with _session(engine) as session:
        return list(
            session.exec(
                select(ImportObservation)
                .where(ImportObservation.import_id == import_id)
                .order_by(ImportObservation.row_index)
            ).all()
        )


def _history_scope(statement, account_id: int, currency: str | None):
    statement = statement.where(CanonicalTransaction.account_id == account_id)
    if currency is not None:
        statement = statement.where(CanonicalTransaction.currency == currency)
    return statement


def canonical_history(
    engine: Engine, account_id: int, currency: str | None = None
) -> tuple[Canonical, ...]:
    """Canonical transactions of a local account, as planner history.

    With ``currency``, only that currency: stable references may only be
    compared within one account and currency (#36), and the planner keys
    them by account alone.
    """
    key = account_key(account_id)
    with _session(engine) as session:
        rows = session.exec(
            _history_scope(select(CanonicalTransaction), account_id, currency).order_by(
                CanonicalTransaction.created_at, CanonicalTransaction.canonical_id
            )
        ).all()
    return tuple(
        Canonical(
            canonical_id=row.canonical_id,
            fingerprint=Fingerprint(
                account=key,
                currency=row.currency,
                posted_on=row.posted_on,
                amount=parse_decimal(row.amount),
                description_key=row.description_key,
            ),
            stable_ref=row.stable_ref,
        )
        for row in rows
    )


# ---------------------------------------------------------------- delivery


def _validate_uuid(canonical_id: str) -> None:
    try:
        valid = str(uuid.UUID(canonical_id)) == canonical_id
    except (TypeError, ValueError, AttributeError):
        valid = False
    if not valid:
        raise ProvenanceError("canonical_id must be a canonical UUID string")


def begin_delivery(engine: Engine, canonical_id: str, sure_account_id: str) -> Delivery:
    """Commit the intent to deliver before any network call.

    Creates a ``pending`` delivery (attempt 1), or moves a ``failed`` one back
    to ``pending`` with the next attempt number. Raises
    ``IllegalDeliveryTransition`` if a delivery is already pending,
    ambiguous or succeeded, or targets a different Sure account.
    """
    _validate_uuid(canonical_id)
    if not isinstance(sure_account_id, str) or not sure_account_id.strip():
        raise ProvenanceError("sure_account_id is required")

    for _ in range(2):
        with _session(engine) as session:
            try:
                with session.begin():
                    now = utc_now()
                    if session.get(CanonicalTransaction, canonical_id) is None:
                        raise ProvenanceError("unknown canonical transaction")
                    existing = session.exec(
                        select(Delivery).where(Delivery.canonical_id == canonical_id)
                    ).first()
                    if existing is None:
                        delivery = Delivery(
                            canonical_id=canonical_id,
                            sure_account_id=sure_account_id,
                            state=DeliveryState.PENDING.value,
                            external_id=canonical_id,
                            attempts=1,
                            created_at=now,
                            updated_at=now,
                        )
                        session.add(delivery)
                        session.flush()
                        return delivery
                    if existing.sure_account_id != sure_account_id:
                        raise IllegalDeliveryTransition(
                            "this canonical is already assigned to another Sure account"
                        )
                    result = session.exec(
                        update(Delivery)
                        .where(Delivery.id == existing.id)
                        .where(Delivery.state == DeliveryState.FAILED.value)
                        .where(Delivery.attempts == existing.attempts)
                        .values(
                            state=DeliveryState.PENDING.value,
                            attempts=Delivery.attempts + 1,
                            updated_at=now,
                        )
                    )
                    if result.rowcount != 1:
                        raise IllegalDeliveryTransition(
                            f"cannot begin delivery from state {existing.state!r}"
                        )
                    session.expire(existing)
                    session.refresh(existing)
                    return existing
            except IntegrityError:
                # A concurrent begin_delivery inserted first; re-check state.
                continue
    raise IllegalDeliveryTransition("delivery is already in progress")


def _transition(
    engine: Engine,
    delivery_id: int,
    attempt: int,
    allowed_from: Iterable[DeliveryState],
    values: dict,
) -> Delivery:
    allowed = [state.value for state in allowed_from]
    with _session(engine) as session, session.begin():
        result = session.exec(
            update(Delivery)
            .where(Delivery.id == delivery_id)
            .where(Delivery.state.in_(allowed))
            .where(Delivery.attempts == attempt)
            .values(updated_at=utc_now(), **values)
        )
        if result.rowcount != 1:
            current = session.get(Delivery, delivery_id)
            if current is None:
                raise IllegalDeliveryTransition("unknown delivery")
            raise IllegalDeliveryTransition(
                f"cannot move delivery from {current.state!r} "
                f"(attempt {current.attempts}) to {values['state']!r} "
                f"for attempt {attempt}"
            )
        return session.get(Delivery, delivery_id)


def mark_delivered(
    engine: Engine, delivery_id: int, *, attempt: int, remote_id: str
) -> Delivery:
    """``pending``/``ambiguous`` -> ``succeeded`` with Sure's transaction ID."""
    if (
        not isinstance(remote_id, str)
        or not remote_id.strip()
        or len(remote_id) > _REMOTE_ID_MAX
    ):
        raise ProvenanceError("remote_id must be a non-empty identifier")
    return _transition(
        engine,
        delivery_id,
        attempt,
        (DeliveryState.PENDING, DeliveryState.AMBIGUOUS),
        {
            "state": DeliveryState.SUCCEEDED.value,
            "remote_id": remote_id,
            "last_error_code": None,
            "delivered_at": utc_now(),
        },
    )


def mark_failed(
    engine: Engine, delivery_id: int, *, attempt: int, code: DeliveryErrorCode | str
) -> Delivery:
    """``pending``/``ambiguous`` -> ``failed`` with a fixed error code."""
    try:
        code = DeliveryErrorCode(code)
    except ValueError:
        raise ProvenanceError("unknown delivery error code") from None
    return _transition(
        engine,
        delivery_id,
        attempt,
        (DeliveryState.PENDING, DeliveryState.AMBIGUOUS),
        {"state": DeliveryState.FAILED.value, "last_error_code": code.value},
    )


def mark_ambiguous(
    engine: Engine,
    delivery_id: int,
    *,
    attempt: int,
    code: DeliveryErrorCode | str | None = None,
) -> Delivery:
    """``pending`` -> ``ambiguous``: the request may have reached Sure.

    ``code`` (a fixed ``DeliveryErrorCode``, e.g. ``review_required``)
    replaces ``last_error_code``; without it the code of an earlier failed
    attempt is cleared, so it is never read as this attempt's reason.
    """
    if code is not None:
        try:
            code = DeliveryErrorCode(code).value
        except ValueError:
            raise ProvenanceError("unknown delivery error code") from None
    return _transition(
        engine,
        delivery_id,
        attempt,
        (DeliveryState.PENDING,),
        {"state": DeliveryState.AMBIGUOUS.value, "last_error_code": code},
    )


def get_delivery(engine: Engine, canonical_id: str) -> Delivery | None:
    with _session(engine) as session:
        return session.exec(
            select(Delivery).where(Delivery.canonical_id == canonical_id)
        ).first()


def deliveries_in_state(engine: Engine, state: DeliveryState | str) -> list[Delivery]:
    """Deliveries in one state, oldest first (e.g. ``pending`` after a crash)."""
    state = DeliveryState(state)
    with _session(engine) as session:
        return list(
            session.exec(
                select(Delivery)
                .where(Delivery.state == state.value)
                .order_by(Delivery.updated_at, Delivery.id)
            ).all()
        )
