"""Shared local reconciliation of one already-normalized statement."""

import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date

from sqlalchemy import Engine
from sqlmodel import Session, select

from core.models.account import Account
from core.models.provenance import ImportOutcome, StatementImport
from core.money import parse_decimal
from core.services import provenance
from core.services.reconciliation import (
    CompleteCoverage,
    Observation,
    Outcome,
    Plan,
    Reason,
    plan_reconciliation,
)

_CURRENCY = re.compile(r"[A-Z]{3}")
_COMPLETED = (ImportOutcome.SUCCEEDED, ImportOutcome.PARTIAL)


@dataclass(frozen=True, slots=True)
class ImportEvidence:
    """Verified source inputs, not a coverage inference or a mapping lookup.

    The caller must resolve the source account, hash the original file bytes,
    and use version-compatible normalization. Dates alone do not establish
    complete coverage: set the flag only with evidence of completeness.
    """

    account_id: int
    file_sha256: str
    source_format: str
    profile_name: str | None = None
    profile_version: int | None = None
    currency: str | None = None
    coverage_start: date | None = None
    coverage_end: date | None = None
    coverage_complete: bool = False


@dataclass(frozen=True, slots=True)
class LocalRowResult:
    row_id: str
    outcome: Outcome
    reason: Reason
    canonical_id: str | None = None
    candidate_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LocalReconciliationResult:
    import_id: int
    outcome: ImportOutcome
    replayed: bool
    rows: tuple[LocalRowResult, ...]
    # Only IDs created by this invocation. Never evidence of remote delivery.
    created_canonical_ids: tuple[str, ...]
    # Replay does not run the planner; the original value is not persisted.
    # Neither an empty nor a nonempty tuple authorizes deletion.
    unconfirmed_canonical_ids: tuple[str, ...] | None


@dataclass(frozen=True, slots=True)
class LocalReconciliationPreview:
    """Advisory local result, not a reservation, UUID allocation or delivery."""

    import_id: int | None
    replayed: bool
    rows: tuple[LocalRowResult, ...]
    unconfirmed_canonical_ids: tuple[str, ...] | None

    @property
    def new_count(self) -> int:
        """Number of canonical IDs that would be created, zero on replay."""
        if self.replayed:
            return 0
        return sum(row.outcome == Outcome.NEW for row in self.rows)

    @property
    def match_count(self) -> int:
        return sum(row.outcome == Outcome.MATCH for row in self.rows)

    @property
    def review_count(self) -> int:
        return sum(row.outcome == Outcome.REVIEW for row in self.rows)


def _validate_preview_evidence(evidence: ImportEvidence) -> None:
    # Apply registers and validates these through provenance.record_import.
    # Preview uses just the write-free part of those same validations.
    provenance._validate_import_fields(
        evidence.file_sha256,
        evidence.source_format,
        evidence.profile_name,
        evidence.profile_version,
        evidence.currency,
    )
    start, end = evidence.coverage_start, evidence.coverage_end
    if any(value is not None and type(value) is not date for value in (start, end)):
        raise provenance.ProvenanceError("coverage dates must be dates")
    if evidence.coverage_complete and (start is None or end is None):
        raise provenance.ProvenanceError("complete coverage needs a start and end date")
    if start is not None and end is not None and start > end:
        raise provenance.ProvenanceError("coverage start must be on or before end")


def preview_local_import(
    engine: Engine,
    evidence: ImportEvidence,
    observations: Sequence[Observation],
) -> LocalReconciliationPreview:
    """Plan on existing local history without recording attempts or observations.

    Use an already initialized database and independently verified inputs as
    with apply. This is advisory: history can change before a later apply and
    must be planned again. NEW rows have no assigned UUID. A completed exact
    replay reports persisted row outcomes without reallocating anything;
    prior unconfirmed IDs are unavailable because they were not stored.
    """
    rows = tuple(observations)
    _validate(evidence, rows)
    _validate_preview_evidence(evidence)
    with Session(engine, expire_on_commit=False) as session:
        if session.get(Account, evidence.account_id) is None:
            raise provenance.OutOfScopeError("unknown mapped local account")
        record = session.exec(
            select(StatementImport)
            .where(StatementImport.account_id == evidence.account_id)
            .where(StatementImport.file_sha256 == evidence.file_sha256)
        ).first()
    if record is not None and record.outcome in _COMPLETED:
        if any(
            getattr(record, key) != value for key, value in asdict(evidence).items()
        ):
            raise provenance.ImportConflictError(
                "these bytes were already imported for this account with different metadata"
            )
        replay = _replay(engine, record.id, ImportOutcome(record.outcome), rows)
        return LocalReconciliationPreview(replay.import_id, True, replay.rows, None)

    coverage = ()
    if evidence.coverage_complete:
        coverage = (
            CompleteCoverage(
                account=provenance.account_key(evidence.account_id),
                currency=evidence.currency,
                start=evidence.coverage_start,
                end=evidence.coverage_end,
            ),
        )
    history = provenance.canonical_history(
        engine, evidence.account_id, evidence.currency
    )
    plan = plan_reconciliation(rows, history, coverage)
    return LocalReconciliationPreview(
        import_id=record.id if record is not None else None,
        replayed=False,
        rows=_row_results(plan),
        unconfirmed_canonical_ids=plan.unconfirmed_canonical_ids,
    )


def _validate(evidence: ImportEvidence, rows: Sequence[Observation]) -> None:
    if type(evidence.account_id) is not int or evidence.account_id < 1:
        raise provenance.ProvenanceError("a mapped local account ID is required")
    if type(evidence.coverage_complete) is not bool:
        raise provenance.ProvenanceError(
            "complete coverage must be an explicit boolean"
        )
    if evidence.coverage_complete and evidence.currency is None:
        raise provenance.ProvenanceError(
            "complete coverage requires a statement currency"
        )
    account = provenance.account_key(evidence.account_id)
    row_ids = set()
    for row in rows:
        if not isinstance(row.row_id, str) or not row.row_id or row.row_id in row_ids:
            raise provenance.ProvenanceError(
                "observation row IDs must be nonempty and unique"
            )
        row_ids.add(row.row_id)
        fp = row.fingerprint
        if fp.account != account:
            raise provenance.OutOfScopeError(
                "observation belongs to a different account"
            )
        if not isinstance(fp.currency, str) or not _CURRENCY.fullmatch(fp.currency):
            raise provenance.ProvenanceError(
                "observation currency must be a three-letter code"
            )
        if evidence.currency is not None and fp.currency != evidence.currency:
            raise provenance.OutOfScopeError(
                "observation currency differs from the statement"
            )
        if type(fp.posted_on) is not date or not isinstance(fp.description_key, str):
            raise provenance.ProvenanceError("invalid normalized observation")
        if row.stable_ref is not None and (
            not isinstance(row.stable_ref, str) or not row.stable_ref.strip()
        ):
            raise provenance.ProvenanceError(
                "stable references must be normalized or None"
            )


def reconcile_local_import(
    engine: Engine,
    evidence: ImportEvidence,
    observations: Sequence[Observation],
) -> LocalReconciliationResult:
    """Record, plan and apply one local statement without remote side effects.

    A completed replay returns the persisted outcomes only if its ordered
    normalized observations and import metadata still agree. It never plans
    again or creates new canonical IDs. If evidence or canonical history moves
    while planning, the caller gets a conflict, not an automatic retry against
    evidence they did not verify. Planner review decisions remain unlinked.

    If another caller completes the import under the same evidence before
    this call can apply it, replay the persisted result after the usual
    row-equality check.
    """
    rows = tuple(observations)
    _validate(evidence, rows)
    record, _ = provenance.record_import(
        engine,
        account_id=evidence.account_id,
        file_sha256=evidence.file_sha256,
        source_format=evidence.source_format,
        profile_name=evidence.profile_name,
        profile_version=evidence.profile_version,
        currency=evidence.currency,
        coverage_start=evidence.coverage_start,
        coverage_end=evidence.coverage_end,
        coverage_complete=evidence.coverage_complete,
    )
    if record.outcome in _COMPLETED:
        return _replay(engine, record.id, ImportOutcome(record.outcome), rows)

    inputs = provenance.planning_inputs(engine, record.id)
    if inputs.evidence_generation != record.evidence_generation:
        raise provenance.StalePlanError("the import's evidence changed before planning")
    plan = plan_reconciliation(rows, inputs.history, inputs.coverage)
    try:
        applied = provenance.apply_plan(
            engine,
            record.id,
            rows,
            plan,
            evidence_generation=inputs.evidence_generation,
            history_count=inputs.history_count,
        )
    except provenance.ImportCompletedConcurrentlyError:
        # The failed claim already confirmed unchanged evidence and a
        # completed outcome, which cannot be altered by a later import.
        current = provenance.get_import(engine, record.id)
        if current is None or current.outcome not in _COMPLETED:
            raise
        return _replay(engine, record.id, ImportOutcome(current.outcome), rows)
    return LocalReconciliationResult(
        import_id=applied.import_id,
        outcome=applied.outcome,
        replayed=False,
        rows=_row_results(plan, applied),
        created_canonical_ids=applied.created,
        unconfirmed_canonical_ids=plan.unconfirmed_canonical_ids,
    )


def _row_results(
    plan: Plan, applied: provenance.ApplyResult | None = None
) -> tuple[LocalRowResult, ...]:
    return tuple(
        LocalRowResult(
            row_id=decision.row_id,
            outcome=decision.outcome,
            reason=decision.reason,
            canonical_id=(
                applied.canonical_ids.get(decision.row_id)
                if applied is not None
                else decision.canonical_ids[0]
                if decision.outcome == Outcome.MATCH
                else None
            ),
            candidate_ids=decision.canonical_ids
            if decision.outcome == Outcome.REVIEW
            else (),
        )
        for decision in plan.decisions
    )


def _replay(
    engine: Engine,
    import_id: int,
    outcome: ImportOutcome,
    rows: Sequence[Observation],
) -> LocalReconciliationResult:
    stored = provenance.observations_for_import(engine, import_id)
    if len(stored) != len(rows):
        raise provenance.ImportConflictError(
            "completed import has different normalized rows"
        )
    for original, row in zip(stored, rows, strict=True):
        fp = row.fingerprint
        if (
            original.row_key,
            original.posted_on,
            parse_decimal(original.amount),
            original.currency,
            original.description_key,
            original.stable_ref,
        ) != (
            row.row_id,
            fp.posted_on,
            fp.amount,
            fp.currency,
            fp.description_key,
            row.stable_ref,
        ):
            raise provenance.ImportConflictError(
                "completed import has different normalized rows"
            )
    return LocalReconciliationResult(
        import_id=import_id,
        outcome=outcome,
        replayed=True,
        rows=tuple(
            LocalRowResult(
                row_id=row.row_key,
                outcome=Outcome(row.outcome),
                reason=Reason(row.reason),
                canonical_id=row.canonical_id,
                candidate_ids=tuple(row.candidate_ids or ()),
            )
            for row in stored
        ),
        created_canonical_ids=(),
        unconfirmed_canonical_ids=None,
    )
