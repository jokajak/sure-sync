"""Read-only history of recent statement imports for the dashboard.

Counts come from grouped queries (no per-import lookups). ``rows`` are the
canonical transactions linked to the import by observations; rows in review
have no canonical transaction and are not counted. Only fixed codes and
counters are returned, never amounts, descriptions or file names.
"""

from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import Engine, case, func
from sqlmodel import Session, select

from core.models.account import Account
from core.models.provenance import (
    Delivery,
    DeliveryState,
    ImportObservation,
    StatementImport,
)

MAX_LIMIT = 100


@dataclass(frozen=True)
class ImportSummary:
    id: int
    account_id: int
    account_name: str | None
    source_format: str
    created_at: datetime
    updated_at: datetime
    outcome: str
    # Delivery-phase code if any, else the import's own error code.
    error_code: str | None
    attempt_count: int
    coverage_start: date | None
    coverage_end: date | None
    rows: int
    # Delivery state succeeded.
    delivered: int
    # No delivery row (nothing was sent).
    not_sent: int
    # Any other delivery state (pending, ambiguous, failed, review).
    needs_review: int


def recent_imports(engine: Engine, limit: int = 20) -> list[ImportSummary]:
    """Newest imports first (by ``updated_at``, then ``created_at``, ``id``)."""
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be an integer from 1 to {MAX_LIMIT}")
    with Session(engine) as session:
        imports = session.exec(
            select(StatementImport)
            .order_by(
                StatementImport.updated_at.desc(),
                StatementImport.created_at.desc(),
                StatementImport.id.desc(),
            )
            .limit(limit)
        ).all()
        if not imports:
            return []
        ids = [record.id for record in imports]
        names = dict(
            session.exec(
                select(Account.id, Account.account_name).where(
                    Account.id.in_({record.account_id for record in imports})
                )
            ).all()
        )
        succeeded = case((Delivery.state == DeliveryState.SUCCEEDED.value, 1), else_=0)
        sent = case((Delivery.id.is_not(None), 1), else_=0)
        counts = {
            import_id: (rows, delivered or 0, sent_rows or 0)
            for import_id, rows, delivered, sent_rows in session.exec(
                select(
                    ImportObservation.import_id,
                    func.count(ImportObservation.canonical_id.distinct()),
                    func.sum(succeeded),
                    func.sum(sent),
                )
                .select_from(ImportObservation)
                .join(
                    Delivery,
                    Delivery.canonical_id == ImportObservation.canonical_id,
                    isouter=True,
                )
                .where(
                    ImportObservation.import_id.in_(ids),
                    ImportObservation.canonical_id.is_not(None),
                )
                .group_by(ImportObservation.import_id)
            ).all()
        }
    summaries = []
    for record in imports:
        rows, delivered, sent_rows = counts.get(record.id, (0, 0, 0))
        summaries.append(
            ImportSummary(
                id=record.id,
                account_id=record.account_id,
                account_name=names.get(record.account_id),
                source_format=record.source_format,
                created_at=record.created_at,
                updated_at=record.updated_at,
                outcome=record.outcome,
                error_code=record.delivery_error_code or record.error_code,
                attempt_count=record.attempt_count,
                coverage_start=record.coverage_start,
                coverage_end=record.coverage_end,
                rows=rows,
                delivered=delivered,
                not_sent=rows - sent_rows,
                needs_review=sent_rows - delivered,
            )
        )
    return summaries
