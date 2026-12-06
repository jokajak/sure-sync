"""Plan one statement import from local evidence without writing or delivering it.

Callers supply normalized, version-compatible keys and canonical history. Use
only genuinely complete coverage intervals, not a range inferred from rows.
An observation identifier is local to this import; a canonical ID is durable.
"""

from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum


@dataclass(frozen=True, slots=True)
class Fingerprint:
    account: str
    currency: str
    posted_on: date
    amount: Decimal
    description_key: str

    def __post_init__(self) -> None:
        if not isinstance(self.amount, Decimal) or not self.amount.is_finite():
            raise ValueError("Fingerprint amount must be a finite Decimal")


@dataclass(frozen=True, slots=True)
class Observation:
    row_id: str
    fingerprint: Fingerprint
    # Already normalized and validated; placeholders must be represented as None.
    stable_ref: str | None = None


@dataclass(frozen=True, slots=True)
class Canonical:
    canonical_id: str
    fingerprint: Fingerprint
    stable_ref: str | None = None


@dataclass(frozen=True, slots=True)
class CompleteCoverage:
    account: str
    currency: str
    start: date
    end: date

    def __post_init__(self) -> None:
        if self.start > self.end:
            raise ValueError("Coverage start must be on or before end")


class Outcome(StrEnum):
    NEW = "new"
    MATCH = "match"
    REVIEW = "review"


class Reason(StrEnum):
    NO_CANDIDATE = "no_candidate"
    STABLE_REF = "stable_ref"
    REPEATED_REF = "repeated_ref"
    CONFLICTING_REF = "conflicting_ref"
    OCCURRENCE = "occurrence"
    SURPLUS_OCCURRENCE = "surplus_occurrence"
    UNCERTAIN_COVERAGE = "uncertain_coverage"
    COVERAGE_SHORTFALL = "coverage_shortfall"
    MIXED_REFS = "mixed_refs"
    POSSIBLE_REISSUED_REF = "possible_reissued_ref"
    NEAR_DATE = "near_date"


@dataclass(frozen=True, slots=True)
class Decision:
    row_id: str
    outcome: Outcome
    reason: Reason
    # MATCH contains exactly one ID; REVIEW lists candidates without assigning
    # them; an empty tuple is valid (e.g. repeated refs in a first export).
    canonical_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Plan:
    decisions: tuple[Decision, ...]
    # Prior canonicals not positively matched in scope declared complete.
    # Includes unresolved candidates. Never authorizes deletion.
    unconfirmed_canonical_ids: tuple[str, ...]


def _ref_key(item: Observation | Canonical) -> tuple[str, str, str] | None:
    if item.stable_ref is None:
        return None
    return item.fingerprint.account, item.fingerprint.currency, item.stable_ref


def _date_key(fingerprint: Fingerprint, offset: int = 0) -> tuple:
    return (
        fingerprint.account,
        fingerprint.currency,
        fingerprint.posted_on.toordinal() + offset,
        fingerprint.amount,
        fingerprint.description_key,
    )


def plan_reconciliation(
    observations: Iterable[Observation],
    history: Iterable[Canonical],
    complete_coverage: Iterable[CompleteCoverage] = (),
) -> Plan:
    """Return a decision for every row, in input order, with no side effects.

    Stable IDs are scoped to account and currency and take priority across the
    entire batch.
    Match content multiplicity only within declared complete coverage. With
    no candidates, an otherwise valid row is new. Date drift never auto-matches.
    """
    rows = tuple(observations)
    known = tuple(history)
    if len({row.row_id for row in rows}) != len(rows):
        raise ValueError("Observation row IDs must be unique within an import")
    if len({record.canonical_id for record in known}) != len(known):
        raise ValueError("Canonical history must contain each canonical ID once")

    coverage_by_scope = defaultdict(list)
    for interval in complete_coverage:
        coverage_by_scope[interval.account, interval.currency].append(interval)

    def is_covered(fingerprint: Fingerprint) -> bool:
        return any(
            window.start <= fingerprint.posted_on <= window.end
            for window in coverage_by_scope[fingerprint.account, fingerprint.currency]
        )

    current_refs = Counter(key for row in rows if (key := _ref_key(row)) is not None)
    historical_refs = defaultdict(list)
    known_groups = defaultdict(list)
    known_dates = defaultdict(list)
    for record in known:
        if (key := _ref_key(record)) is not None:
            historical_refs[key].append(record)
        known_groups[record.fingerprint].append(record)
        known_dates[_date_key(record.fingerprint)].append(record)

    results: dict[str, Decision] = {}
    used: set[str] = set()
    # Reserve canonicals implicated in unresolved stable-ID evidence so the
    # content fallback cannot give them to a different row in this export.
    reserved: set[str] = set()
    deferred = defaultdict(list)
    new_candidates: list[tuple[Observation, Reason]] = []

    def decide(
        row: Observation,
        outcome: Outcome,
        reason: Reason,
        candidates: Iterable[Canonical] = (),
    ) -> None:
        ids = tuple(sorted(item.canonical_id for item in candidates))
        results[row.row_id] = Decision(row.row_id, outcome, reason, ids)
        if outcome == Outcome.MATCH:
            used.update(ids)

    for row in rows:
        key = _ref_key(row)
        candidates = historical_refs[key] if key is not None else []
        if key is not None and (current_refs[key] > 1 or len(candidates) > 1):
            unresolved = [
                *candidates,
                *(
                    item
                    for item in known_groups[row.fingerprint]
                    if item.stable_ref is None
                ),
            ]
            decide(row, Outcome.REVIEW, Reason.REPEATED_REF, unresolved)
            reserved.update(item.canonical_id for item in unresolved)
        elif candidates:
            if candidates[0].fingerprint == row.fingerprint:
                decide(row, Outcome.MATCH, Reason.STABLE_REF, candidates)
            else:
                unresolved = [
                    *candidates,
                    *(
                        item
                        for item in known_groups[row.fingerprint]
                        if item.stable_ref is None
                    ),
                ]
                decide(row, Outcome.REVIEW, Reason.CONFLICTING_REF, unresolved)
                reserved.update(item.canonical_id for item in unresolved)
        else:
            deferred[row.fingerprint].append(row)

    def new_or_near_date(row: Observation, new_reason: Reason) -> None:
        candidates = [
            record
            for offset in (-1, 1)
            for record in known_dates[_date_key(row.fingerprint, offset)]
            if record.canonical_id not in used
            and (row.stable_ref is None or record.stable_ref is None)
        ]
        if candidates:
            decide(row, Outcome.REVIEW, Reason.NEAR_DATE, candidates)
        else:
            decide(row, Outcome.NEW, new_reason)

    for fingerprint, group in deferred.items():
        available = sorted(
            (
                item
                for item in known_groups[fingerprint]
                if item.canonical_id not in used
            ),
            key=lambda item: item.canonical_id,
        )
        with_ref = [row for row in group if row.stable_ref is not None]
        without_ref = [row for row in group if row.stable_ref is None]
        unreferenced = [item for item in available if item.stable_ref is None]

        if with_ref and available:
            # Permit binding only when the residual group is genuinely 1:1.
            # A different unmatched stable ID still counts against complete
            # coverage, even though it is not itself a compatible candidate.
            covered = is_covered(fingerprint)
            if (
                covered
                and len(group) == len(available) == 1
                and unreferenced
                and unreferenced[0].canonical_id not in reserved
            ):
                decide(with_ref[0], Outcome.MATCH, Reason.OCCURRENCE, unreferenced)
            else:
                if covered and len(group) < len(available):
                    reason = Reason.COVERAGE_SHORTFALL
                elif len(unreferenced) < len(available):
                    # The bank may have issued a new ID for an old row. Do not
                    # bind it or guess which row is new from content alone.
                    reason = Reason.POSSIBLE_REISSUED_REF
                else:
                    reason = Reason.MIXED_REFS
                for row in group:
                    decide(row, Outcome.REVIEW, reason, available)
            continue

        for row in with_ref:
            new_candidates.append((row, Reason.NO_CANDIDATE))

        if not available:
            for row in without_ref:
                new_candidates.append((row, Reason.NO_CANDIDATE))
            continue
        if not without_ref:
            continue
        if not is_covered(fingerprint):
            for row in without_ref:
                decide(row, Outcome.REVIEW, Reason.UNCERTAIN_COVERAGE, available)
        elif any(
            item.canonical_id in reserved
            or ((key := _ref_key(item)) is not None and len(historical_refs[key]) > 1)
            for item in available
        ):
            for row in without_ref:
                decide(row, Outcome.REVIEW, Reason.CONFLICTING_REF, available)
        elif len(without_ref) < len(available):
            for row in without_ref:
                decide(row, Outcome.REVIEW, Reason.COVERAGE_SHORTFALL, available)
        else:
            # The rows have equal content and no stable refs. Assign
            # interchangeable occurrences deterministically and retain extras.
            for position, row in enumerate(
                sorted(without_ref, key=lambda item: item.row_id)
            ):
                if position < len(available):
                    decide(row, Outcome.MATCH, Reason.OCCURRENCE, [available[position]])
                else:
                    new_candidates.append((row, Reason.SURPLUS_OCCURRENCE))

    # Exact matches across every group must be known before considering nearby
    # dates. Otherwise results could depend on the input's group order.
    for row, new_reason in new_candidates:
        new_or_near_date(row, new_reason)

    return Plan(
        decisions=tuple(results[row.row_id] for row in rows),
        unconfirmed_canonical_ids=tuple(
            sorted(
                item.canonical_id
                for item in known
                if item.canonical_id not in used and is_covered(item.fingerprint)
            )
        ),
    )
