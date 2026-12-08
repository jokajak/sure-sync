from sqlalchemy import func
from sqlmodel import Session, select

from core.db import get_engine
from core.helpers.clock import utc_now
from core.models.account import Account
from core.models.account_sync import AccountSync
from core.models.provenance import CanonicalTransaction, Delivery, DeliveryState


def create_account(account: Account) -> bool:
    with Session(get_engine()) as session:
        session.add(account)
        session.commit()
        session.refresh(account)

    return account.id is not None


def get_account_by_id(account_id: int) -> Account:
    with Session(get_engine()) as session:
        account = session.get(Account, account_id)
        return account


def get_accounts():
    with Session(get_engine()) as session:
        statement = select(Account)
        results = session.exec(statement)
        return results.all()


def update_account(account_id: int, updated_data: Account) -> bool:
    with Session(get_engine()) as session:
        account = get_account_by_id(account_id)
        if not account:
            return False

        account_data = updated_data.model_dump(exclude_unset=True)
        for key, value in account_data.items():
            setattr(account, key, value)

        session.add(account)
        session.commit()
        session.refresh(account)
        return True


def delete_account(account_id: int) -> bool:
    with Session(get_engine()) as session:
        account = get_account_by_id(account_id)
        if not account:
            return False

        session.delete(account)
        session.commit()
        return True


def upsert_account_sync(account_id: int):
    with Session(get_engine()) as session:
        statement = select(AccountSync).where(AccountSync.account_id == account_id)
        account_sync = session.execute(statement).scalar_one_or_none()

        if not account_sync:
            account_sync = AccountSync(account_id=account_id)

        account_sync.last_synced_at = utc_now()
        session.add(account_sync)
        session.commit()
        session.refresh(account_sync)

        return account_sync


def get_account_sync():
    with Session(get_engine()) as session:
        statement = select(AccountSync)
        results = session.exec(statement)
        return results.all()


def get_dashboard_account_sync():
    """Combine legacy last-sync records with confirmed deliveries, without writes."""
    with Session(get_engine()) as session:
        legacy = {
            record.account_id: record
            for record in session.exec(
                select(AccountSync).order_by(AccountSync.last_synced_at)
            )
        }
        confirmed = session.exec(
            select(Account.id, func.max(Delivery.delivered_at))
            .select_from(Account)
            .join(CanonicalTransaction, CanonicalTransaction.account_id == Account.id)
            .join(
                Delivery,
                (Delivery.canonical_id == CanonicalTransaction.canonical_id)
                & (Delivery.sure_account_id == Account.sure_account_id),
            )
            .where(
                Delivery.state == DeliveryState.SUCCEEDED,
                Delivery.delivered_at.is_not(None),
            )
            .group_by(Account.id)
        )
        for account_id, timestamp in confirmed:
            prior = legacy.get(account_id)
            if prior is None or timestamp > prior.last_synced_at:
                legacy[account_id] = AccountSync(
                    id=prior.id if prior else None,
                    account_id=account_id,
                    created_at=prior.created_at if prior else timestamp,
                    last_synced_at=timestamp,
                )
        return [legacy[account_id] for account_id in sorted(legacy)]
