from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime
from sqlmodel import Field, SQLModel

from core.helpers.clock import utc_now


class Account(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    sure_account_id: str
    bank_name: str
    account_id: str
    account_name: str

    created_at: datetime = Field(
        default_factory=utc_now, sa_type=DateTime(timezone=False)
    )
    updated_at: datetime = Field(
        default_factory=utc_now, sa_type=DateTime(timezone=False)
    )
    bank_id: Optional[str] = Field(default=None)
    notes: Optional[str] = Field(default=None)
