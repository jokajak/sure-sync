import os
from typing import Annotated
from unicodedata import category

from fastapi import APIRouter, HTTPException, Query, Response

from core import config
from core.models.account import Account
from core.models.stats import AppStats
from core.services.account_service import (
    create_account,
    delete_account,
    get_account_by_id,
    get_dashboard_account_sync,
    update_account,
)
from core.services.account_service import get_accounts as get_all_accounts
from core.services.transaction_service import (
    LOG_MAX_CURSOR_LENGTH,
    LOG_MAX_PAGE_SIZE,
    LOG_PAGE_SIZE,
    LogOrder,
    LogStatus,
    get_transaction_page,
)

router = APIRouter(prefix="/api")


@router.get("/stats")
async def stats():
    # Resolve at request time so the path always follows core.config.
    return AppStats.load(os.path.join(config.DATA_PATH, "stats.json"))


def _validate_bank_id(bank_id: str | None) -> None:
    # Bank IDs are opaque text. Reject hidden characters instead of silently
    # rewriting an identifier and possibly creating an ambiguous mapping.
    if bank_id and any(ch.isspace() or category(ch) in {"Cc", "Cf"} for ch in bank_id):
        raise HTTPException(
            422,
            "Bank ID cannot contain spaces or invisible characters.",
        )


@router.post("/accounts")
async def create_accounts(account: Account):
    _validate_bank_id(account.bank_id)
    success = create_account(account)
    return {"account": account, "success": success}


@router.get("/accounts")
async def get_accounts():
    return get_all_accounts()


@router.get("/accounts/{account_id}")
async def get_account(account_id: int):
    account = get_account_by_id(account_id)
    if account:
        return account
    return {"error": "Account not found"}


@router.put("/accounts/{account_id}")
async def edit_account(account_id: int, account: Account):
    _validate_bank_id(account.bank_id)
    success = update_account(account_id, account)
    return {"success": success}


@router.delete("/accounts/{account_id}")
async def remove_account(account_id: int):
    success = delete_account(account_id)
    return {"success": success}


@router.get("/transactions")
def get_transactions(
    response: Response,
    start_date: Annotated[str | None, Query(max_length=64)] = None,
    end_date: Annotated[str | None, Query(max_length=64)] = None,
    status: LogStatus = "all",
    order: LogOrder = "oldest",
    limit: Annotated[int, Query(ge=1, le=LOG_MAX_PAGE_SIZE)] = LOG_PAGE_SIZE,
    cursor: Annotated[str | None, Query(max_length=LOG_MAX_CURSOR_LENGTH)] = None,
):
    try:
        page = get_transaction_page(
            start_date=start_date,
            end_date=end_date,
            status=status,
            order=order,
            limit=limit,
            cursor=cursor,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    response.headers["Cache-Control"] = "no-store"
    if page.next_cursor:
        response.headers["X-Next-Cursor"] = page.next_cursor
    return page.rows


@router.get("/accounts-sync")
def get_accounts_sync(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return get_dashboard_account_sync()
