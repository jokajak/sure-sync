"""Durable, idempotent delivery of canonical transactions to Sure (#7).

This joins the delivery state machine in ``core.services.provenance`` to the
idempotent client in ``core.clients.transactions_client``. Nothing here is
wired into the worker, web or CLI yet. See docs/sure-delivery.md ("Durable
delivery") for the full rules; in short:

``deliver_canonical``
    1. Builds the Sure payload from the stored canonical row (date, signed
       amount, currency) plus the display text the caller passes (the
       canonical row stores only a normalized ``description_key``, never the
       payee, so the name is never invented). Invalid input raises
       ``DeliveryInputError`` before anything is written or sent.
    2. Asks ``supports_idempotency()`` (a read-only GET). If support is not
       confirmed nothing is written locally and nothing is sent: the result is
       ``refused``. There is no fallback to the legacy ``create()`` path.
    3. Commits the intent (``begin_delivery`` -> ``pending``) before the POST.
       A concurrent caller for the same canonical gets
       ``IllegalDeliveryTransition`` here and sends nothing.
    4. Sends with ``deliver_with_retry`` (``external_id`` = canonical UUID,
       ``source`` = ``SURE_SOURCE``) and records the result:
       ``created``/``existing`` -> ``succeeded`` with Sure's id; a definite
       no-write failure -> ``failed`` with a fixed code; ``ambiguous`` ->
       ``ambiguous``; ``review:*`` -> ``ambiguous`` with ``review_required``.
       An unexpected exception after the intent was committed also leaves the
       row ``ambiguous`` (and is re-raised).

``recover_deliveries``
    Reconciles stale pending or ambiguous deliveries by read-only lookup.
    A positively matched remote entry can be recorded as succeeded. A miss,
    an error, or conflicting evidence cannot establish that an earlier POST
    did not write, and never triggers another POST. A field-shape capability
    probe cannot change that conclusion.

Default log lines carry fixed labels and codes only; the canonical UUID,
Sure ids, amounts and text go to ``log_sensitive``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from sqlalchemy.engine import Engine
from sqlmodel import Session

from core.helpers.clock import utc_now
from core.helpers.errors import (
    DELIVERY_CREATED,
    DELIVERY_EXISTING,
    DELIVERY_FAILED_PREFIX,
    DELIVERY_REVIEW_PREFIX,
    INVALID_TRANSACTION,
    SURE_API_ERROR,
    SURE_IDEMPOTENCY_NOT_CONFIRMED,
)
from core.helpers.logger import log, log_sensitive
from core.models.delivery_result import (
    LOOKUP_ABSENT,
    LOOKUP_FOUND,
    LOOKUP_MISMATCH,
)
from core.models.provenance import (
    CanonicalTransaction,
    Delivery,
    DeliveryErrorCode,
    DeliveryState,
)
from core.models.transaction import Transaction
from core.money import AmountError, ofx_amount_to_nature, validate_sure_amount
from core.services import provenance
from core.services.provenance import IllegalDeliveryTransition, ProvenanceError

# A pending/ambiguous row younger than this may belong to a delivery that is
# still running; recovery leaves it alone. Comfortably longer than one
# deliver_with_retry (three 10 s requests plus backoff).
DEFAULT_STALE_AFTER = timedelta(minutes=5)


class DeliveryInputError(ProvenanceError):
    """The canonical row and caller input cannot form a valid Sure payload."""


@dataclass(frozen=True, slots=True)
class DeliveryText:
    """Display text for the Sure entry, supplied by the caller.

    Not stored on the canonical row (only a normalized matching key is), and
    not part of the evidence check, so a rename in Sure does not matter.
    """

    name: str
    description: str | None = None
    notes: str | None = None


class DeliveryStatus(StrEnum):
    # Stored ``succeeded``; Sure's id in ``remote_id``.
    DELIVERED = "delivered"
    # Stored ``failed``: Sure provably wrote nothing. A later run may re-send.
    FAILED = "failed"
    # Stored ``ambiguous``: may have been written. Run recover_deliveries.
    AMBIGUOUS = "ambiguous"
    # Stored ``ambiguous`` + ``review_required``: a person must decide.
    REVIEW = "review"
    # Idempotency not confirmed: nothing written locally, nothing sent.
    REFUSED = "refused"
    # Another attempt is in flight (row ``pending``).
    IN_PROGRESS = "in_progress"


@dataclass(frozen=True, slots=True)
class DeliveryOutcome:
    canonical_id: str
    status: DeliveryStatus
    # Stored state afterwards (None if no delivery row exists).
    state: DeliveryState | None
    attempt: int | None = None
    remote_id: str | None = None
    # Safe code: the client's delivery state for this attempt (e.g.
    # ``failed:sure_api_error:422``), or a fixed word.
    code: str | None = None
    # Number of POSTs this call sent.
    posts: int = 0
    # The row was changed by someone else before this call could record its
    # own result; ``status``/``state`` describe the row as found.
    raced: bool = False


class RecoveryAction(StrEnum):
    # The lookup found our entry with matching evidence: now ``succeeded``.
    DELIVERED = "delivered"
    # Found with different evidence, or marked review_required: left ambiguous.
    REVIEW = "review"
    # Left as is (lookup could not confirm a match).
    UNRESOLVED = "unresolved"
    # Not touched: too recent, or changed by another worker meanwhile.
    SKIPPED = "skipped"


@dataclass(frozen=True, slots=True)
class RecoveryItem:
    canonical_id: str
    delivery_id: int
    action: RecoveryAction
    # Fixed word saying why (e.g. ``lookup_unknown``, ``no_text``).
    reason: str
    remote_id: str | None = None
    mismatched_fields: tuple[str, ...] = ()
    delivery: DeliveryOutcome | None = None


@dataclass(frozen=True, slots=True)
class RecoveryReport:
    items: tuple[RecoveryItem, ...]

    def count(self, action: RecoveryAction) -> int:
        return sum(1 for item in self.items if item.action == action)


# ------------------------------------------------------------------ payload


def _canonical(engine: Engine, canonical_id: str) -> CanonicalTransaction:
    with Session(engine, expire_on_commit=False) as session:
        canonical = session.get(CanonicalTransaction, canonical_id)
    if canonical is None:
        raise ProvenanceError("unknown canonical transaction")
    return canonical


def _transaction(
    canonical: CanonicalTransaction,
    sure_account_id: str,
    text: DeliveryText | None,
) -> Transaction:
    """The Sure payload for ``canonical``; ``text`` may be None for a lookup.

    The canonical amount is signed as in the statement (positive = money
    into the account, as OFX ``TRNAMT``), so it maps to Sure like
    ``Transaction.from_ofx_data``: an absolute amount plus a nature.
    """
    if not isinstance(sure_account_id, str) or not sure_account_id.strip():
        raise DeliveryInputError("sure_account_id is required")
    try:
        amount, nature = ofx_amount_to_nature(canonical.amount)
        validate_sure_amount(amount)
    except AmountError:
        raise DeliveryInputError("the canonical amount cannot be sent") from None
    name = description = notes = None
    if text is not None:
        if not isinstance(text, DeliveryText):
            raise DeliveryInputError("text must be a DeliveryText")
        if not isinstance(text.name, str) or not text.name.strip():
            raise DeliveryInputError("a non-blank name is required")
        name, description, notes = text.name, text.description, text.notes
    return Transaction(
        account_id=sure_account_id,
        date=canonical.posted_on.isoformat(),
        amount=amount,
        name=name,
        description=description,
        notes=notes,
        currency=canonical.currency,
        nature=nature,
    )


# ---------------------------------------------------------------- results


# Client failure codes that prove Sure wrote nothing, and the stored code.
# Anything else reported as failed is recorded as ambiguous (fail closed).
def _failure_code(client_code: str) -> DeliveryErrorCode | None:
    if client_code == f"{SURE_API_ERROR}:connection":
        return DeliveryErrorCode.CONNECTION_ERROR
    if client_code in (f"{SURE_API_ERROR}:{s}" for s in (401, 403, 422)):
        return DeliveryErrorCode.HTTP_CLIENT_ERROR
    if client_code == INVALID_TRANSACTION:
        return DeliveryErrorCode.INVALID_PAYLOAD
    if client_code == SURE_IDEMPOTENCY_NOT_CONFIRMED:
        return DeliveryErrorCode.IDEMPOTENCY_UNSUPPORTED
    return None


def _status_of(row: Delivery | None) -> DeliveryStatus | None:
    if row is None:
        return None
    if row.state == DeliveryState.SUCCEEDED:
        return DeliveryStatus.DELIVERED
    if row.state == DeliveryState.FAILED:
        return DeliveryStatus.FAILED
    if row.state == DeliveryState.PENDING:
        return DeliveryStatus.IN_PROGRESS
    if row.last_error_code == DeliveryErrorCode.REVIEW_REQUIRED:
        return DeliveryStatus.REVIEW
    return DeliveryStatus.AMBIGUOUS


def _outcome(row: Delivery, *, code=None, posts=0, raced=False) -> DeliveryOutcome:
    return DeliveryOutcome(
        canonical_id=row.canonical_id,
        status=_status_of(row),
        state=DeliveryState(row.state),
        attempt=row.attempts,
        remote_id=row.remote_id,
        code=code,
        posts=posts,
        raced=raced,
    )


def _valid_remote_id(value) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 255


def _record(engine: Engine, delivery: Delivery, result) -> tuple[Delivery, bool]:
    """Store the client's ``DeliveryResult`` for this attempt.

    Returns ``(row, raced)``. If another worker changed the row first (a
    recovery that judged it stale), nothing is overwritten and the row is
    returned as found.
    """
    state = result.state
    attempt = delivery.attempts
    try:
        if state in (DELIVERY_CREATED, DELIVERY_EXISTING) and _valid_remote_id(
            result.remote_id
        ):
            return (
                provenance.mark_delivered(
                    engine, delivery.id, attempt=attempt, remote_id=result.remote_id
                ),
                False,
            )
        if state.startswith(DELIVERY_REVIEW_PREFIX):
            return (
                provenance.mark_ambiguous(
                    engine,
                    delivery.id,
                    attempt=attempt,
                    code=DeliveryErrorCode.REVIEW_REQUIRED,
                ),
                False,
            )
        if state.startswith(DELIVERY_FAILED_PREFIX):
            code = _failure_code(state[len(DELIVERY_FAILED_PREFIX) :])
            if code is not None:
                return (
                    provenance.mark_failed(
                        engine, delivery.id, attempt=attempt, code=code
                    ),
                    False,
                )
        # DELIVERY_AMBIGUOUS, or anything not recognised as a definite no-write.
        return provenance.mark_ambiguous(engine, delivery.id, attempt=attempt), False
    except IllegalDeliveryTransition:
        log("delivery.record raced")
        return provenance.get_delivery(engine, delivery.canonical_id), True


# ----------------------------------------------------------------- deliver


def deliver_canonical(
    engine: Engine,
    client,
    canonical_id: str,
    sure_account_id: str,
    *,
    text: DeliveryText,
    attempts: int = 3,
    backoff=1.0,
    sleep=None,
) -> DeliveryOutcome:
    """Start one canonical delivery, retrying only proven no-write failures.

    ``client`` is a ``TransactionsClient`` (or anything with
    ``supports_idempotency`` and ``deliver_with_retry``). Raises
    ``DeliveryInputError`` / ``ProvenanceError`` for bad input before any
    write, and ``IllegalDeliveryTransition`` if a delivery for this canonical
    is already pending, ambiguous or succeeded (nothing is sent then).
    """
    canonical = _canonical(engine, canonical_id)
    transaction = _transaction(canonical, sure_account_id, text)

    if not client.supports_idempotency():
        log(f"delivery.deliver refused code={SURE_IDEMPOTENCY_NOT_CONFIRMED}")
        existing = provenance.get_delivery(engine, canonical_id)
        return DeliveryOutcome(
            canonical_id=canonical_id,
            status=DeliveryStatus.REFUSED,
            state=DeliveryState(existing.state) if existing else None,
            attempt=existing.attempts if existing else None,
            remote_id=existing.remote_id if existing else None,
            code=SURE_IDEMPOTENCY_NOT_CONFIRMED,
        )

    existing = provenance.get_delivery(engine, canonical_id)
    if (
        existing is not None
        and existing.state == DeliveryState.FAILED
        and existing.last_error_code == DeliveryErrorCode.REMOTE_NOT_FOUND
    ):
        # A legacy lookup miss never established that the write did not happen.
        raise IllegalDeliveryTransition("delivery requires reconciliation")

    # The intent is durable before the POST: a crash from here on leaves a
    # pending row that recover_deliveries resolves by lookup.
    delivery = provenance.begin_delivery(engine, canonical_id, sure_account_id)
    log_sensitive(
        f"[DELIVERY] canonical={canonical_id} attempt={delivery.attempts} "
        f"account={sure_account_id}"
    )
    try:
        result = client.deliver_with_retry(
            transaction,
            delivery.external_id,
            attempts=attempts,
            backoff=backoff,
            sleep=sleep,
        )
    except BaseException:
        # The request may have reached Sure: never leave it looking unsent.
        log("delivery.deliver error state=ambiguous")
        _record_ambiguous_quietly(engine, delivery)
        raise

    row, raced = _record(engine, delivery, result)
    outcome = _outcome(row, code=result.state, posts=result.attempts, raced=raced)
    log(
        f"delivery.deliver status={outcome.status} attempt={delivery.attempts} "
        f"posts={result.attempts}{' raced' if raced else ''}"
    )
    log_sensitive(
        f"[DELIVERY] canonical={canonical_id} state={result.state} "
        f"remote_id={result.remote_id}"
    )
    return outcome


def _record_ambiguous_quietly(engine: Engine, delivery: Delivery) -> None:
    try:
        provenance.mark_ambiguous(engine, delivery.id, attempt=delivery.attempts)
    except Exception:  # the original error matters more; the row stays pending
        log("delivery.deliver error state=pending")


# ----------------------------------------------------------------- recover


def recover_deliveries(
    engine: Engine,
    client,
    *,
    sure_account_id: str | None = None,
    stale_after: timedelta = DEFAULT_STALE_AFTER,
    now: datetime | None = None,
    window_days: int | None = None,
) -> RecoveryReport:
    """Resolve ``pending``/``ambiguous`` deliveries by looking them up in Sure.

    Recovery never sends a POST. ``now`` (naive UTC) and ``stale_after``
    leave recent rows alone; neither proves an older attempt did not write.
    Pass ``sure_account_id`` to scope recovery to a single Sure account.
    """
    if sure_account_id is not None and (
        not isinstance(sure_account_id, str) or not sure_account_id.strip()
    ):
        raise DeliveryInputError("sure_account_id is required")
    cutoff = (now or utc_now()) - stale_after
    lookup_kwargs = {} if window_days is None else {"window_days": window_days}
    items: list[RecoveryItem] = []
    seen: set[int] = set()

    for row in provenance.deliveries_in_state(engine, DeliveryState.PENDING):
        if sure_account_id is not None and row.sure_account_id != sure_account_id:
            continue
        seen.add(row.id)
        if row.updated_at > cutoff:
            items.append(_item(row, RecoveryAction.SKIPPED, "recent"))
            continue
        try:
            row = provenance.mark_ambiguous(engine, row.id, attempt=row.attempts)
        except IllegalDeliveryTransition:
            items.append(_item(row, RecoveryAction.SKIPPED, "raced"))
            continue
        items.append(_resolve(engine, client, row, lookup_kwargs))

    for row in provenance.deliveries_in_state(engine, DeliveryState.AMBIGUOUS):
        if sure_account_id is not None and row.sure_account_id != sure_account_id:
            continue
        if row.id in seen:
            continue
        seen.add(row.id)
        if row.updated_at > cutoff:
            items.append(_item(row, RecoveryAction.SKIPPED, "recent"))
            continue
        items.append(_resolve(engine, client, row, lookup_kwargs))

    for row in provenance.deliveries_in_state(engine, DeliveryState.FAILED):
        if sure_account_id is not None and row.sure_account_id != sure_account_id:
            continue
        if row.id in seen or row.last_error_code != DeliveryErrorCode.REMOTE_NOT_FOUND:
            continue
        # An older lookup miss is not proof of no write either.
        items.append(_item(row, RecoveryAction.REVIEW, "legacy_lookup_miss"))

    report = RecoveryReport(items=tuple(items))
    log(
        "delivery.recover " + " ".join(f"{a}={report.count(a)}" for a in RecoveryAction)
    )
    return report


def _item(row: Delivery, action: RecoveryAction, reason: str, **kw) -> RecoveryItem:
    log(f"delivery.recover item action={action} reason={reason}")
    log_sensitive(f"[RECOVER] canonical={row.canonical_id} action={action}")
    return RecoveryItem(
        canonical_id=row.canonical_id,
        delivery_id=row.id,
        action=action,
        reason=reason,
        **kw,
    )


def _resolve(engine, client, row, lookup_kwargs):
    """Resolve one ``ambiguous`` row (see the module docstring)."""
    canonical = _canonical(engine, row.canonical_id)
    try:
        lookup_txn = _transaction(canonical, row.sure_account_id, None)
    except DeliveryInputError:
        return _item(row, RecoveryAction.UNRESOLVED, "invalid_canonical")
    lookup = client.find_by_external_id(lookup_txn, row.external_id, **lookup_kwargs)

    if lookup.status == LOOKUP_FOUND:
        if row.last_error_code == DeliveryErrorCode.REVIEW_REQUIRED:
            return _item(row, RecoveryAction.REVIEW, "review_required")
        if not _valid_remote_id(lookup.remote_id):
            return _item(row, RecoveryAction.UNRESOLVED, "lookup_unknown")
        try:
            done = provenance.mark_delivered(
                engine, row.id, attempt=row.attempts, remote_id=lookup.remote_id
            )
        except IllegalDeliveryTransition:
            return _item(row, RecoveryAction.SKIPPED, "raced")
        return _item(
            done,
            RecoveryAction.DELIVERED,
            "found",
            remote_id=done.remote_id,
            delivery=_outcome(done),
        )
    if lookup.status == LOOKUP_MISMATCH:
        # Our key, but not our transaction (edited in Sure, or a reused key):
        # never delivered, never re-sent.
        return _item(
            row,
            RecoveryAction.REVIEW,
            "evidence_mismatch",
            remote_id=lookup.remote_id,
            mismatched_fields=lookup.mismatched_fields,
        )
    if row.last_error_code == DeliveryErrorCode.REVIEW_REQUIRED:
        return _item(row, RecoveryAction.REVIEW, "review_required")
    if lookup.status == LOOKUP_ABSENT:
        return _item(row, RecoveryAction.UNRESOLVED, "lookup_absent")
    return _item(row, RecoveryAction.UNRESOLVED, "lookup_unknown")


__all__ = [
    "DEFAULT_STALE_AFTER",
    "DeliveryInputError",
    "DeliveryOutcome",
    "DeliveryStatus",
    "DeliveryText",
    "RecoveryAction",
    "RecoveryItem",
    "RecoveryReport",
    "deliver_canonical",
    "recover_deliveries",
]
