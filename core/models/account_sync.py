from datetime import datetime

from sqlalchemy import DateTime
from sqlmodel import Field, SQLModel


class AccountSync(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    account_id: int
    last_synced_at: datetime = Field(
        default_factory=datetime.utcnow, sa_type=DateTime(timezone=False)
    )
    created_at: datetime = Field(
        default_factory=datetime.utcnow, sa_type=DateTime(timezone=False)
    )
