"""Reusable account-mapping helpers shared by the CLI and (later) the dashboard."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterable

from sqlmodel import Session, select

from core.db import get_engine
from core.models.account import Account

MASK_PREFIX = "•" * 4


def mask_account_number(number: str | None, visible: int = 4) -> str:
    """Mask an account number, keeping only the last ``visible`` characters.

    ``"123456789"`` -> ``"••••6789"``. Empty values return ``""``.
    """
    if not number:
        return ""
    return MASK_PREFIX + str(number)[-visible:]


def _mapping_query(bank_id: str | None, account_id: str):
    return select(Account).where(
        Account.bank_id == bank_id, Account.account_id == account_id
    )


def find_mapping(bank_id: str | None, account_id: str) -> Account | None:
    with Session(get_engine()) as session:
        return session.exec(_mapping_query(bank_id, account_id)).first()


def upsert_mapping(
    *,
    bank_id: str | None,
    account_id: str,
    sure_account_id: str,
    bank_name: str,
    account_name: str,
    notes: str | None = None,
) -> tuple[Account, bool]:
    """Create or update the mapping keyed by ``(bank_id, account_id)``.

    Returns ``(account, created)``.
    """
    with Session(get_engine()) as session:
        account = session.exec(_mapping_query(bank_id, account_id)).first()
        created = account is None
        # Explicit tz-aware timestamps: sqlmodel>=0.0.50 rejects the naive
        # values produced by the model's datetime.utcnow default factories.
        now = datetime.now(timezone.utc)
        if created:
            account = Account(
                bank_id=bank_id,
                account_id=account_id,
                sure_account_id=sure_account_id,
                bank_name=bank_name,
                account_name=account_name,
                notes=notes,
                created_at=now,
                updated_at=now,
            )
        else:
            account.sure_account_id = sure_account_id
            account.bank_name = bank_name
            account.account_name = account_name
            if notes is not None:
                account.notes = notes
            account.updated_at = now
        session.add(account)
        session.commit()
        session.refresh(account)
        return account, created


def mapping_to_public_dict(account: Account) -> dict:
    """Serializable view of a mapping with the bank account number masked."""
    return {
        "id": account.id,
        "bank_id": account.bank_id,
        "bank_name": account.bank_name,
        "account_number": mask_account_number(account.account_id),
        "account_name": account.account_name,
        "sure_account_id": account.sure_account_id,
    }


def sure_account_ids(sure_accounts: Iterable[dict]) -> set[str]:
    """IDs of Sure accounts as returned by ``ApiClient.get_accounts()``."""
    return {str(a["id"]) for a in sure_accounts if a.get("id") is not None}
