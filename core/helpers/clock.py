"""One timestamp contract for stored columns: naive datetimes holding UTC.

Every model column is ``DateTime(timezone=False)``. Writing an aware value
there is not portable: PostgreSQL casts it through the session time zone, so a
non-UTC session would shift it. Callers convert at the boundary instead.
"""

from datetime import UTC, datetime


def utc_now() -> datetime:
    """Current UTC time as a naive datetime (replaces ``datetime.utcnow``)."""
    return datetime.now(UTC).replace(tzinfo=None)


def to_naive_utc(value: datetime) -> datetime:
    """Normalize an aware datetime to naive UTC; naive input is taken as UTC."""
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)
