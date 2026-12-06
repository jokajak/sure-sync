from sqlmodel import SQLModel, Field, Session, create_engine
from datetime import datetime
from typing import Optional
from decimal import Decimal
from core.money import parse_decimal

class Transaction(SQLModel, table=True):
        id: int | None = Field(default=None, primary_key=True)
        account_id: int
        date: str
        description: str
        # Canonical fixed-point decimal string (e.g. "5.10"), never REAL:
        # SQLite floats (and Numeric on SQLite) are not exact. Existing
        # databases with a REAL column need a migration, which belongs to the
        # Alembic chain introduced for issue #2.
        amount: str
        currency: str
        nature: str
        is_successful: bool = Field(default=True)
        is_duplicate: bool = Field(default=False)
        message: Optional[str] = Field(default=None)
   
        created_at: datetime = Field(default_factory=datetime.utcnow)

        @property
        def amount_decimal(self) -> Decimal:
                # str(): rows written before this change may hold a REAL.
                return parse_decimal(str(self.amount))

