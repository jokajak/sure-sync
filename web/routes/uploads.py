"""Opt-in browser intake for the existing, single-route import pilot."""

import hmac
import json
import os
import re
import secrets
import time
from contextlib import suppress
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from core.db import get_engine
from core.helpers.labels import file_label
from core.services.local_reconciliation import preview_local_import
from web.auth import auth_mode, get_dashboard_credentials
from worker.milestone_route import browser_route_prefix, load_route
from worker.parsers.milestone_statement import MAX_STATEMENT_BYTES, prepare_statement
from worker.processors.milestone_processor import verify_route

router = APIRouter(prefix="/api/statement-upload")
TOKEN = re.compile(r"[0-9a-f]{32}\.(csv|ofx|qfx)")
PROOF = re.compile(r"[0-9a-f]{64}")
PREVIEW_SECONDS = 15 * 60
# Never sign previews with a known/empty password when dashboard auth is off.
# A process restart invalidates outstanding unauthenticated previews.
_UNAUTHENTICATED_PREVIEW_KEY = secrets.token_bytes(32)


def uploads_enabled():
    mode = auth_mode()
    return (
        os.getenv("SURE_SYNC_BROWSER_UPLOADS") == "true"
        and bool(os.getenv("SURE_SYNC_IMPORT_ROUTE"))
        and (
            mode == "enabled"
            or (
                mode == "disabled"
                and os.getenv("SURE_SYNC_ALLOW_UNAUTHENTICATED_UPLOADS") == "true"
            )
        )
    )


def _check_request(request, operation):
    if not uploads_enabled():
        raise HTTPException(404, "Browser uploads are not enabled.")
    # No cross-origin allowance: a site cannot send this custom header
    # without a successful CORS preflight, even when dashboard auth is off.
    if request.headers.get("X-Sure-Sync-Upload") != operation or request.headers.get(
        "Sec-Fetch-Site"
    ) not in (None, "same-origin"):
        raise HTTPException(403, "Use the Sure Sync upload page.")


def _inbox():
    return Path(os.getenv("CONSUME_PATH", "/app/consume"))


def _staging(inbox):
    path = inbox / ".browser-uploads"
    path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink() or not path.is_dir() or path.stat().st_mode & 0o077:
        raise OSError("upload staging must be a private directory")
    return path


def _clean_expired(staging):
    cutoff = time.time() - PREVIEW_SECONDS
    for path in staging.iterdir():
        if TOKEN.fullmatch(path.name):
            try:
                if path.stat(follow_symlinks=False).st_mtime < cutoff:
                    path.unlink()
            except FileNotFoundError:
                pass


def _preview(path):
    route = load_route(os.environ["SURE_SYNC_IMPORT_ROUTE"])
    if path.suffix not in ({".csv"} if route.csv_profile else {".ofx", ".qfx"}):
        raise ValueError("format does not match route")
    engine = get_engine()
    account_name = verify_route(engine, route)
    statement = prepare_statement(
        path,
        account_id=route.account_id,
        binding=route.binding,
        csv_profile=route.csv_profile,
        complete_ofx=route.complete_ofx,
    )
    result = preview_local_import(engine, statement.evidence, statement.observations)
    route_prefix = browser_route_prefix(route)
    signature = json.dumps(
        [path.name, route_prefix, statement.evidence.file_sha256, asdict(result)],
        sort_keys=True,
    ).encode()
    _, password = get_dashboard_credentials()
    key = password.encode() if password is not None else _UNAUTHENTICATED_PREVIEW_KEY
    proof = hmac.digest(key, signature, "sha256").hex()
    return result, route_prefix, proof, account_name


def _json(payload, status=200):
    return JSONResponse(
        payload, status_code=status, headers={"Cache-Control": "no-store"}
    )


@router.post("/preview")
async def upload_preview(request: Request):
    _check_request(request, "preview")
    if request.headers.get("Content-Type") != "application/octet-stream":
        raise HTTPException(415, "Send one statement file.")
    suffix = request.headers.get("X-Statement-Format", "").lower()
    if suffix not in {"csv", "ofx", "qfx"}:
        raise HTTPException(415, "Choose a CSV, OFX, or QFX file.")

    path = None
    keep = False
    try:
        staging = await run_in_threadpool(_staging, _inbox())
        await run_in_threadpool(_clean_expired, staging)
        path = staging / f"{uuid4().hex}.{suffix}"
        size = 0
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb", buffering=0) as output:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_STATEMENT_BYTES:
                    raise HTTPException(413, "Statement exceeds the 16 MiB limit.")
                if await run_in_threadpool(output.write, chunk) != len(chunk):
                    raise OSError("incomplete statement write")
            await run_in_threadpool(os.fsync, output.fileno())
        result, _, proof, account_name = await run_in_threadpool(_preview, path)
        response = _json(
            {
                "token": path.name,
                "proof": proof,
                "account": account_name,
                "new": result.new_count,
                "matched": result.match_count,
                "needs_review": result.review_count,
                "exact_replay": result.replayed,
            }
        )
        keep = True
        return response
    except (ValueError, SQLAlchemyError):
        raise HTTPException(
            422, "Preview refused. Check the statement and account mapping."
        ) from None
    except OSError:
        raise HTTPException(503, "Statement storage is unavailable.") from None
    finally:
        if path is not None and not keep:
            with suppress(OSError):
                path.unlink(missing_ok=True)


@router.post("/confirm")
def confirm_upload(request: Request):
    _check_request(request, "confirm")
    token = request.headers.get("X-Statement-Token", "")
    proof = request.headers.get("X-Statement-Proof", "")
    if not TOKEN.fullmatch(token) or not PROOF.fullmatch(proof):
        raise HTTPException(400, "A valid upload preview is required.")
    inbox = _inbox()
    try:
        path = _staging(inbox) / token
        if path.stat(follow_symlinks=False).st_mtime < time.time() - PREVIEW_SECONDS:
            path.unlink(missing_ok=True)
            raise HTTPException(409, "Preview expired. Upload the file again.")
        _, prefix, current_proof, _ = _preview(path)
        if not hmac.compare_digest(proof, current_proof):
            raise HTTPException(409, "Preview changed. Preview the file again.")
        # The worker observes only its inbox, not staging. Rename the exact
        # parsed file on the same filesystem. The source is consumed once.
        destination = inbox / f"{prefix}{token}"
        path.rename(destination)
    except FileNotFoundError:
        raise HTTPException(
            409, "Preview no longer exists or was already submitted."
        ) from None
    except (ValueError, SQLAlchemyError):
        raise HTTPException(
            409, "Preview is no longer valid. Preview the file again."
        ) from None
    except OSError:
        raise HTTPException(503, "Statement storage is unavailable.") from None
    return _json({"status": "queued", "reference": file_label(destination.name)}, 202)
