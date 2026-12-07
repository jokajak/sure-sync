"""Bind an explicitly selected saved account to an OFX browser upload."""

import re
from pathlib import Path

from sqlalchemy import or_
from sqlmodel import Session, select

from core.helpers.errors import IMPORT_NEEDS_REVIEW
from core.helpers.file import ArchiveError, archive_file, move
from core.helpers.labels import file_label
from core.helpers.logger import log
from core.models.account import Account
from core.models.account_sync import AccountSync
from core.services.account_resolver import AccountBinding, SourceAccount
from worker.handlers.intake_readiness import snapshot
from worker.milestone_route import (
    BROWSER_UPLOAD_PREFIX,
    ImportRoute,
    browser_route_prefix,
)

MAPPED_UPLOAD_PREFIX = "browser-upload-mapped-"
MAPPED_UPLOAD = re.compile(
    rf"{MAPPED_UPLOAD_PREFIX}([1-9][0-9]{{0,17}})-"
    r"([0-9a-f]{32})-([0-9a-f]{64})-([0-9a-f]{32}\.(?:ofx|qfx))"
)


class MappedUploadError(ValueError):
    """A diagnostic safe to show without account identifiers."""


def mapped_route(engine, account_id):
    with Session(engine) as session:
        account = session.get(Account, account_id)
        if (
            not account
            or not account.account_id.strip()
            or not account.sure_account_id.strip()
        ):
            raise MappedUploadError(
                "This saved account mapping is missing or incomplete."
            )
        other = session.exec(
            select(Account.id)
            .where(
                Account.sure_account_id == account.sure_account_id,
                Account.id != account_id,
            )
            .limit(1)
        ).first()
        if other is not None:
            raise MappedUploadError(
                "More than one mapping points to this Sure account."
            )
        bank_scope = (
            Account.bank_id == account.bank_id
            if account.bank_id
            else or_(Account.bank_id.is_(None), Account.bank_id == "")
        )
        duplicate = session.exec(
            select(Account.id)
            .where(
                Account.id != account_id,
                Account.account_id == account.account_id,
                bank_scope,
            )
            .limit(1)
        ).first()
        if duplicate is not None:
            raise MappedUploadError(
                "More than one mapping has the same statement account identifiers."
            )
        legacy = session.exec(
            select(AccountSync.id).where(AccountSync.account_id == account_id).limit(1)
        ).first()
        if legacy is not None:
            raise MappedUploadError(
                "This account has legacy file-drop imports. Browser upload cannot safely "
                "reconcile them yet."
            )
        source = SourceAccount(
            account_id=account.account_id, bank_id=account.bank_id or None
        )
        return ImportRoute(
            account_id, AccountBinding(source, account.sure_account_id)
        ), account.account_name


def mapping_tag(route):
    return (
        browser_route_prefix(route)
        .removeprefix(BROWSER_UPLOAD_PREFIX)
        .removesuffix("-")
    )


def mapped_destination(route, file_sha256, token):
    return f"{MAPPED_UPLOAD_PREFIX}{route.account_id}-{mapping_tag(route)}-{file_sha256}-{token}"


def process_mapped_upload(
    path, engine, client, *, processed_dir, failed_dir, stats, stats_path
):
    # Imported here so parser/route modules need not import the worker processor.
    from worker.processors.milestone_processor import MilestoneProcessor

    path = Path(path)
    identity = snapshot(path)
    if identity is None:
        return
    try:
        match = MAPPED_UPLOAD.fullmatch(path.name)
        if match is None:
            raise MappedUploadError("Invalid browser handoff.")
        account_id, confirmed_tag, expected_sha256, _ = match.groups()
        route, _ = mapped_route(engine, int(account_id))
        if confirmed_tag != mapping_tag(route):
            raise MappedUploadError("Saved mapping changed after confirmation.")
    except MappedUploadError:
        log(f"upload.mapping_changed file={file_label(path.name)}")
        try:
            move(
                path,
                archive_file(Path(failed_dir) / "needs-review", None, None, path.name),
                expected_identity=identity,
            )
        except ArchiveError:
            log(f"upload.archive_failed file={file_label(path.name)}")
        stats.on_failure(path.name, IMPORT_NEEDS_REVIEW, stats_path)
        return
    MilestoneProcessor(
        engine,
        client,
        route,
        processed_dir=processed_dir,
        failed_dir=failed_dir,
        stats=stats,
        stats_path=stats_path,
        mapped_upload=True,
    ).process(path, expected_sha256=expected_sha256)
