from dataclasses import dataclass

from core.helpers.errors import (
    DELIVERY_CREATED,
    DELIVERY_EXISTING,
    DELIVERY_REVIEW_PREFIX,
)


@dataclass(frozen=True)
class DeliveryResult:
    """Final outcome of ``TransactionsClient.deliver_with_retry`` (#7).

    ``state`` is one of ``created``, ``existing``, ``ambiguous``,
    ``review:<code>`` or ``failed:<code>`` (see ``core.helpers.errors.is_safe_delivery_state``);
    it never contains payees, amounts, identifiers or URLs.
    """

    state: str
    remote_id: str | None = None
    # Number of POSTs sent (0 when delivery was refused before sending).
    attempts: int = 0
    # Parsed Retry-After of a final 429 (seconds; inf if too large to
    # represent), None if absent or malformed. It may guide when a read-only
    # reconciliation check runs; it never schedules another POST.
    retry_after_seconds: float | None = None

    @property
    def delivered(self) -> bool:
        """Sure holds the entry for this external_id (new or pre-existing)."""
        return self.state in (DELIVERY_CREATED, DELIVERY_EXISTING)

    @property
    def needs_review(self) -> bool:
        """Sure returned an entry that does not match; a person must decide."""
        return self.state.startswith(DELIVERY_REVIEW_PREFIX)


# Statuses of ``TransactionsClient.find_by_external_id`` (#7): a read-only
# lookup of our own entry by (account, SURE_SOURCE, external_id).
LOOKUP_FOUND = "found"
LOOKUP_MISMATCH = "mismatch"
LOOKUP_ABSENT = "absent"
LOOKUP_UNKNOWN = "unknown"


@dataclass(frozen=True)
class LookupResult:
    """Outcome of a read-only lookup by ``external_id``.

    ``remote_id`` is set for ``found`` and (when exactly one row matched the
    key) ``mismatch``; ``mismatched_fields`` holds fixed words only.
    """

    status: str
    remote_id: str | None = None
    mismatched_fields: tuple[str, ...] = ()
