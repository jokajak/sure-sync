import logging
from datetime import datetime
from typing import Annotated
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException, Path, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from core.clients.api_client import ApiClient
from core.config import API_KEY, API_URL
from core.db import get_engine, init_db
from core.helpers.file import apply_umask
from core.services.account_service import get_accounts
from core.services.import_history import recent_imports
from core.services.transaction_service import (
    LOG_MAX_CURSOR_LENGTH,
    LOG_MAX_PAGE_SIZE,
    LOG_PAGE_SIZE,
    LogStatus,
    get_transaction_page,
)
from web.auth import BasicAuthMiddleware, log_auth_status
from web.import_display import explain_code, import_status
from web.routes.api import router as api_router
from web.routes.uploads import mapped_uploads_enabled, uploads_enabled
from web.routes.uploads import router as upload_router
from worker.mapped_upload import MappedUploadError, mapped_route, mapping_tag

logger = logging.getLogger(__name__)

# Restrict permissions of files we create (sqlite db, stats.json)
apply_umask()

app = FastAPI()
app.add_middleware(BasicAuthMiddleware)
app.include_router(api_router)
app.include_router(upload_router)

api_client = ApiClient(base_url=API_URL, api_key=API_KEY)

# Serve the static files for the dashboard
app.mount("/static", StaticFiles(directory="web/static"), name="static")
templates = Jinja2Templates(directory="web/templates")


@app.on_event("startup")
def startup_event():
    log_auth_status()
    init_db()
    print("Database initialised successfully.")


# @app.get("/")
# def read_root():
#     return {"status": "online"}


def _sure_account_options(accounts: list[dict]) -> list[dict[str, str]]:
    options = []
    for account in accounts:
        label = account["name"]
        institution = account.get("institution_name")
        if isinstance(institution, str) and institution.strip():
            label += f" ({institution.strip()})"
        if currency := account.get("currency"):
            label += f" ({currency})"
        classification = "/".join(
            str(account[key]).title()
            for key in ("classification", "account_type")
            if account.get(key)
        )
        if classification:
            label += f" [{classification}]"
        options.append({"id": str(account["id"]), "label": label})
    return options


@app.get("/")
def home(
    request: Request,
    status: LogStatus = "all",
    limit: Annotated[int, Query(ge=1, le=LOG_MAX_PAGE_SIZE)] = LOG_PAGE_SIZE,
    cursor: Annotated[str | None, Query(max_length=LOG_MAX_CURSOR_LENGTH)] = None,
):
    try:
        uploads = get_transaction_page(
            status=status, order="newest", limit=limit, cursor=cursor
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    def upload_url(new_status, new_cursor=None):
        params = {"status": new_status, "limit": limit}
        if new_cursor is not None:
            params["cursor"] = new_cursor
        return f"/?{urlencode(params)}#transaction-uploads"

    imports = [
        (item, *import_status(item), explain_code(item.error_code))
        for item in recent_imports(get_engine())
    ]
    accounts = get_accounts()
    # A Sure outage must not hide the local import history above.
    sure_unavailable = False
    try:
        sure_accounts = api_client.get_accounts()
        filtered_accounts = [
            a
            for a in accounts
            if a.sure_account_id in {sa["id"] for sa in sure_accounts}
        ]
        recent_transactions = {}
        for account in filtered_accounts:
            response = api_client.get_transactions(
                params={"account_id": account.sure_account_id}
            )
            txs = response.get("transactions", [])

            if txs:
                raw_date = txs[0].get("date")
                dt = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
                recent_transactions[account.sure_account_id] = dt.strftime(
                    "%A, %b %d, %Y"
                )
            else:
                recent_transactions[account.sure_account_id] = None
    except Exception as exc:
        # Type only: exception text may carry remote response details.
        logger.warning("Sure account lookup failed: %s", type(exc).__name__)
        sure_unavailable = True
        sure_accounts, filtered_accounts, recent_transactions = [], [], {}

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        headers={"Cache-Control": "no-store"},
        context={
            "imports": imports,
            "sure_unavailable": sure_unavailable,
            "sure_accounts": _sure_account_options(sure_accounts),
            "uploads_enabled": uploads_enabled(),
            "filtered_accounts": filtered_accounts,
            "recent_transactions": recent_transactions,
            "account_names": {account.id: account.account_name for account in accounts},
            "uploads": uploads.rows,
            "upload_status": status,
            "upload_filters": [
                (name, label, upload_url(name))
                for name, label in (
                    ("all", "All uploads"),
                    ("success", "Success"),
                    ("failed", "Failed"),
                    ("duplicate", "Duplicate"),
                )
            ],
            "newest_upload_url": upload_url(status),
            "older_upload_url": (
                upload_url(status, uploads.next_cursor) if uploads.next_cursor else None
            ),
        },
    )


@app.get("/settings", response_class=HTMLResponse)
def settings(request: Request):
    return RedirectResponse(url="/settings/accounts")


@app.get("/settings/accounts", response_class=HTMLResponse)
def accounts(request: Request):
    sure_accounts = _sure_account_options(api_client.get_accounts())
    accounts = get_accounts()
    sure_account_names = {account["id"]: account["label"] for account in sure_accounts}
    return templates.TemplateResponse(
        request=request,
        name="accounts.html",
        headers={"Cache-Control": "no-store"},
        context={
            "sure_accounts": sure_accounts,
            "accounts": accounts,
            "sure_account_names": sure_account_names,
            "mapped_uploads_enabled": mapped_uploads_enabled(),
        },
    )


@app.get("/upload", response_class=HTMLResponse)
def upload(request: Request):
    if not uploads_enabled():
        raise HTTPException(404, "Browser uploads are not enabled.")
    if mapped_uploads_enabled():
        return RedirectResponse(url="/settings/accounts", status_code=303)
    return templates.TemplateResponse(
        request=request,
        name="upload.html",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/settings/accounts/{account_id}/upload", response_class=HTMLResponse)
def upload_for_account(
    request: Request, account_id: Annotated[int, Path(ge=1, lt=10**18)]
):
    if not mapped_uploads_enabled():
        raise HTTPException(404, "Saved account uploads are not enabled.")
    try:
        route, account_name = mapped_route(get_engine(), account_id)
    except MappedUploadError as error:
        raise HTTPException(409, str(error)) from None
    target = next(
        (
            a["label"]
            for a in _sure_account_options(api_client.get_accounts())
            if a["id"] == route.binding.sure_account_id
        ),
        None,
    )
    if target is None:
        raise HTTPException(409, "The mapped Sure account is not available.")
    return templates.TemplateResponse(
        request=request,
        name="upload.html",
        headers={"Cache-Control": "no-store"},
        context={
            "account_id": account_id,
            "account_name": account_name,
            "sure_target": target,
            "binding_tag": mapping_tag(route),
        },
    )
