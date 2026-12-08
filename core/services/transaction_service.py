import base64
import binascii
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import String, and_, case, cast, func, or_, union_all
from sqlmodel import Session, delete, select

from core.db import get_engine
from core.helpers.clock import to_naive_utc
from core.models.creation_result import CreationResult
from core.models.provenance import CanonicalTransaction, Delivery, DeliveryState
from core.models.transaction import Transaction
from core.models.transaction_db import Transaction as TransactionDb
from core.money import to_api_string


def create_transaction(
    account_id: int, transaction: Transaction, result: CreationResult
) -> bool:
    with Session(get_engine()) as session:
        transaction_db = TransactionDb(
            account_id=account_id,
            date=transaction.date,
            description=transaction.description,
            amount=to_api_string(transaction.amount),
            currency=transaction.currency,
            nature=transaction.nature,
            is_successful=result.is_successful,
            is_duplicate=result.is_duplicate,
            message=result.message,
        )
        session.add(transaction_db)
        session.commit()
        session.refresh(transaction_db)


def truncate_transactions():
    with Session(get_engine()) as session:
        statement = delete(TransactionDb)
        session.exec(statement)
        session.commit()


LogStatus = Literal["all", "success", "failed", "duplicate"]
DashboardLogStatus = Literal["all", "success", "failed", "duplicate", "unconfirmed"]
LogOrder = Literal["oldest", "newest"]
LOG_PAGE_SIZE = 50
LOG_MAX_PAGE_SIZE = 200
LOG_MAX_CURSOR_LENGTH = 512


@dataclass(frozen=True)
class DashboardLogRow:
    id: int
    created_at: datetime
    account_id: int
    date: str
    description: str
    amount: str
    currency: str
    message: str | None
    outcome: str


@dataclass(frozen=True)
class TransactionLogPage:
    rows: list[TransactionDb] | list[DashboardLogRow]
    next_cursor: str | None


def _decode_cursor(
    cursor: str, scope: list, *, mixed: bool = False
) -> tuple[datetime, int]:
    try:
        raw = base64.b64decode(cursor, altchars=b"-_", validate=True)
        timestamp, row_id, cursor_scope = json.loads(raw)
        if (
            not isinstance(timestamp, str)
            or type(row_id) is not int
            or not 0 < abs(row_id) <= 2**63 - 1
            or (not mixed and row_id < 0)
            or cursor_scope != scope
        ):
            raise ValueError
        return parse_dt(timestamp), row_id
    except (ValueError, TypeError, binascii.Error, OverflowError, RecursionError):
        raise ValueError("Invalid transaction log cursor for these filters.") from None


def get_transaction_page(
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    status: DashboardLogStatus = "all",
    order: LogOrder = "oldest",
    limit: int = LOG_PAGE_SIZE,
    cursor: str | None = None,
    include_deliveries: bool = False,
) -> TransactionLogPage:
    if type(limit) is not int or not 1 <= limit <= LOG_MAX_PAGE_SIZE:
        raise ValueError("Invalid transaction log page size.")
    if status not in {"all", "success", "failed", "duplicate"} and not (
        include_deliveries and status == "unconfirmed"
    ):
        raise ValueError("Invalid transaction log status.")
    if order not in {"oldest", "newest"}:
        raise ValueError("Invalid transaction log order.")
    try:
        start = parse_dt(start_date) if start_date is not None else None
        end = parse_dt(end_date) if end_date is not None else None
    except (ValueError, OverflowError):
        raise ValueError("Invalid transaction log date filter.") from None
    if start is not None and end is not None and start >= end:
        raise ValueError("Transaction log start_date must precede end_date.")
    scope = [
        start.isoformat() if start is not None else None,
        end.isoformat() if end is not None else None,
        status,
        order,
    ]

    engine = get_engine()
    if include_deliveries:
        # Scope cursors to this view. Negative delivery IDs cannot collide
        # with legacy log IDs when their timestamps are equal.
        scope.append("dashboard-deliveries")
        legacy = select(
            TransactionDb.id,
            TransactionDb.created_at,
            TransactionDb.account_id,
            TransactionDb.date,
            TransactionDb.description,
            TransactionDb.amount,
            TransactionDb.currency,
            TransactionDb.message,
            case(
                (TransactionDb.is_duplicate.is_(True), "duplicate"),
                (TransactionDb.is_successful.is_(True), "success"),
                else_="failed",
            ).label("outcome"),
        )
        durable = (
            select(
                (-Delivery.id).label("id"),
                func.coalesce(Delivery.delivered_at, Delivery.updated_at).label(
                    "created_at"
                ),
                CanonicalTransaction.account_id,
                cast(CanonicalTransaction.posted_on, String).label("date"),
                CanonicalTransaction.description_key.label("description"),
                CanonicalTransaction.amount,
                CanonicalTransaction.currency,
                Delivery.last_error_code.label("message"),
                case(
                    (Delivery.state == DeliveryState.SUCCEEDED, "success"),
                    (Delivery.state == DeliveryState.FAILED, "failed"),
                    else_="unconfirmed",
                ).label("outcome"),
            )
            .select_from(Delivery)
            .join(
                CanonicalTransaction,
                CanonicalTransaction.canonical_id == Delivery.canonical_id,
            )
        )
        log = union_all(legacy, durable).subquery()
        statement = select(log)
        ts, pk = log.c.created_at, log.c.id
        if status != "all":
            statement = statement.where(log.c.outcome == status)
    else:
        statement = select(TransactionDb)
        ts, pk = TransactionDb.created_at, TransactionDb.id
        if status == "duplicate":
            statement = statement.where(TransactionDb.is_duplicate.is_(True))
        elif status != "all":
            statement = statement.where(
                TransactionDb.is_duplicate.is_(False),
                TransactionDb.is_successful.is_(status == "success"),
            )

    if engine.dialect.name == "sqlite":
        # SQLite compares datetime text. Legacy records may omit their
        # fractional seconds; normalize both old and new rows to six digits.
        plain = func.replace(cast(ts, String), "T", " ")
        ts = case(
            (func.length(plain) == 19, plain + ".000000"),
            else_=func.substr(plain + "000000", 1, 26),
        )

    def bound(value: datetime):
        if engine.dialect.name == "sqlite":
            return value.isoformat(sep=" ", timespec="microseconds")
        return value

    if start is not None:
        statement = statement.where(ts > bound(start))
    if end is not None:
        statement = statement.where(ts <= bound(end))

    if cursor is not None:
        if not 1 <= len(cursor) <= LOG_MAX_CURSOR_LENGTH:
            raise ValueError("Invalid transaction log cursor for these filters.")
        after_dt, after_id = _decode_cursor(cursor, scope, mixed=include_deliveries)
        after_ts = bound(after_dt)
        if order == "newest":
            statement = statement.where(
                or_(ts < after_ts, and_(ts == after_ts, pk < after_id))
            )
        else:
            statement = statement.where(
                or_(ts > after_ts, and_(ts == after_ts, pk > after_id))
            )
    if order == "newest":
        statement = statement.order_by(ts.desc(), pk.desc())
    else:
        statement = statement.order_by(ts.asc(), pk.asc())

    with Session(engine) as session:
        if include_deliveries:
            rows = [
                DashboardLogRow(**row)
                for row in session.execute(statement.limit(limit + 1)).mappings()
            ]
        else:
            rows = list(session.exec(statement.limit(limit + 1)).all())
    if len(rows) <= limit:
        return TransactionLogPage(rows, None)

    page_rows = rows[:limit]
    last = page_rows[-1]
    value = json.dumps(
        [last.created_at.isoformat(), last.id, scope], separators=(",", ":")
    )
    next_cursor = base64.urlsafe_b64encode(value.encode()).decode()
    return TransactionLogPage(page_rows, next_cursor)


def parse_dt(value: str):
    # Stored timestamps are naive UTC; compare like with like.
    return to_naive_utc(datetime.fromisoformat(value))
