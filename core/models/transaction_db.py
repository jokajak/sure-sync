from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import DateTime
from sqlmodel import Field, SQLModel

from core.helpers.clock import utc_now
from core.money import parse_decimal


class Transaction(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    account_id: int
    date: str
    description: str
    # Canonical fixed-point decimal string (e.g. "5.10"), never REAL:
    # SQLite floats (and Numeric on SQLite) are not exact. Revision
    # 0002_exact_transaction_amount converts legacy REAL columns.
    amount: str
    currency: str
    nature: str
    is_successful: bool = Field(default=True)
    is_duplicate: bool = Field(default=False)
    message: Optional[str] = Field(default=None)

    created_at: datetime = Field(
        default_factory=utc_now, sa_type=DateTime(timezone=False)
    )

    @property
    def amount_decimal(self) -> Decimal:
        # str(): tolerate a non-string value from an unmigrated database.
        return parse_decimal(str(self.amount))
