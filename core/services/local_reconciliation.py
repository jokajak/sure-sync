"""Shared local reconciliation of one already-normalized statement."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from sqlalchemy import Engine

from core.models.provenance import ImportOutcome
from core.money import parse_decimal
from core.services import provenance
from core.services.reconciliation import (
    Observation,
    Outcome,
    Reason,
    plan_reconciliation,
)

_CURRENCY = re.compile(r"[A-Z]{3}")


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

    If another caller completes the import between planning and applying, the
    import is replayed from the persisted rows (after the same row-equality
    check), the same as a completed replay.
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
    if record.outcome in (ImportOutcome.SUCCEEDED, ImportOutcome.PARTIAL):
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
        # Another caller completed the import between planning and applying.
        # Return the persisted result, the same as a completed replay, after
        # the same row-equality check. Any other failure is re-raised.
        current = provenance.get_import(engine, record.id)
        if current is None or current.outcome not in (
            ImportOutcome.SUCCEEDED.value,
            ImportOutcome.PARTIAL.value,
        ):
            raise
        return _replay(engine, record.id, ImportOutcome(current.outcome), rows)
    return LocalReconciliationResult(
        import_id=applied.import_id,
        outcome=applied.outcome,
        replayed=False,
        rows=tuple(
            LocalRowResult(
                row_id=decision.row_id,
                outcome=decision.outcome,
                reason=decision.reason,
                canonical_id=applied.canonical_ids.get(decision.row_id),
                candidate_ids=decision.canonical_ids
                if decision.outcome == Outcome.REVIEW
                else (),
            )
            for decision in plan.decisions
        ),
        created_canonical_ids=applied.created,
        unconfirmed_canonical_ids=plan.unconfirmed_canonical_ids,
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
