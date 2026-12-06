from datetime import datetime
from typing import Optional

from sqlmodel import Session, delete, select

from core.db import get_engine
from core.helpers.clock import to_naive_utc
from core.models.creation_result import CreationResult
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


def get_all_transactions(
    start_date: Optional[str] = None, end_date: Optional[str] = None
):
    with Session(get_engine()) as session:
        statement = select(TransactionDb)
        if start_date:
            statement = statement.where(TransactionDb.created_at > parse_dt(start_date))
        if end_date:
            statement = statement.where(TransactionDb.created_at <= parse_dt(end_date))

        statement = statement.order_by(TransactionDb.created_at.asc())

        results = session.exec(statement)
        return results.all()


def parse_dt(value: str):
    # Stored timestamps are naive UTC; compare like with like.
    return to_naive_utc(datetime.fromisoformat(value))
