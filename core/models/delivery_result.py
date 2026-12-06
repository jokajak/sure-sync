from dataclasses import dataclass

from core.helpers.errors import DELIVERY_CREATED, DELIVERY_EXISTING


@dataclass(frozen=True)
class DeliveryResult:
    """Final outcome of ``TransactionsClient.deliver_with_retry`` (#7).

    ``state`` is one of ``created``, ``existing``, ``ambiguous`` or
    ``failed:<code>`` (see ``core.helpers.errors.is_safe_delivery_state``);
    it never contains payees, amounts, identifiers or URLs.
    """

    state: str
    remote_id: str | None = None
    # Number of POSTs sent (0 when delivery was refused before sending).
    attempts: int = 0

    @property
    def delivered(self) -> bool:
        """Sure holds the entry for this external_id (new or pre-existing)."""
        return self.state in (DELIVERY_CREATED, DELIVERY_EXISTING)
