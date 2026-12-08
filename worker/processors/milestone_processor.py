"""Opt-in worker path from stable file through durable reconciliation and Sure."""

from datetime import timedelta
from pathlib import Path
from threading import Lock

from sqlalchemy import Engine
from sqlmodel import Session

from core.helpers.errors import (
    IMPORT_NEEDS_REVIEW,
    SURE_API_ERROR,
    SURE_IDEMPOTENCY_NOT_CONFIRMED,
    classify_error,
    delivery_failed,
)
from core.helpers.file import (
    ArchiveError,
    archive_file,
    check_archive_destination,
    move,
)
from core.helpers.labels import file_label
from core.helpers.logger import log, log_sensitive
from core.models.account import Account
from core.models.provenance import DeliveryErrorCode, DeliveryState
from core.services import provenance
from core.services.delivery import (
    DeliveryStatus,
    DeliveryText,
    deliver_canonical,
    recover_deliveries,
)
from core.services.local_reconciliation import reconcile_local_import
from core.services.reconciliation import Outcome
from worker.handlers.intake_readiness import snapshot
from worker.milestone_route import ImportRoute
from worker.parsers.milestone_statement import prepare_statement

# Old failed rows recorded after a list miss are not evidence of no write.
_PROVEN_NOT_WRITTEN = {
    DeliveryErrorCode.CONNECTION_ERROR,
    DeliveryErrorCode.HTTP_CLIENT_ERROR,
    DeliveryErrorCode.INVALID_PAYLOAD,
    DeliveryErrorCode.IDEMPOTENCY_UNSUPPORTED,
}


def verify_route(engine: Engine, route: ImportRoute) -> str:
    """Verify the operator's configured target still matches the local account."""
    with Session(engine) as session:
        account = session.get(Account, route.account_id)
        source = route.binding.source
        if (
            account is None
            or account.sure_account_id != route.binding.sure_account_id
            or (
                source.account_id is not None
                and account.account_id != source.account_id
            )
            or (source.bank_id is not None and account.bank_id != source.bank_id)
        ):
            raise ValueError("import route does not match a saved account")
        return account.account_name


class MilestoneProcessor:
    def __init__(
        self,
        engine,
        client,
        route,
        *,
        processed_dir,
        failed_dir,
        stats,
        stats_path,
        mapped_upload=False,
    ):
        self.engine = engine
        self.client = client
        self.route = route
        self.mapped_upload = mapped_upload
        self.processed_dir = Path(processed_dir)
        self.failed_dir = Path(failed_dir)
        self.stats = stats
        self.stats_path = stats_path
        self.lock = Lock()

    def recover(self, *, stale_after=timedelta(minutes=5)):
        """Look up pending/ambiguous sends for this account. Never re-POST."""
        with self.lock:
            verify_route(self.engine, self.route)
            return self._recover(stale_after)

    def _recover(self, stale_after):
        return recover_deliveries(
            self.engine,
            self.client,
            stale_after=stale_after,
            sure_account_id=self.route.binding.sure_account_id,
        )

    def process(self, file_path, *, expected_sha256=None):
        with self.lock:
            self._process(Path(file_path), expected_sha256)

    def _process(self, path, expected_sha256):
        label = file_label(path.name)
        identity = snapshot(path)
        if identity is None:
            return
        review = archive_file(self.failed_dir / "needs-review", None, None, path.name)
        rejected = archive_file(self.failed_dir, None, None, path.name)
        try:
            verify_route(self.engine, self.route)
            statement = prepare_statement(
                path,
                account_id=self.route.account_id,
                binding=self.route.binding,
                csv_profile=self.route.csv_profile,
                complete_ofx=self.route.complete_ofx,
                mapped_upload=self.mapped_upload,
            )
            if snapshot(path) != identity:
                log(f"intake.changed file={label}")
                return
            dates = [row.fingerprint.posted_on for row in statement.observations]
            if (
                expected_sha256 is not None
                and statement.evidence.file_sha256 != expected_sha256
            ):
                raise ValueError("Upload changed after confirmation.")
            if self.mapped_upload:
                from worker.mapped_upload import mapped_route

                current, _ = mapped_route(self.engine, self.route.account_id)
                if current != self.route:
                    raise ValueError("Saved mapping changed after confirmation.")
            # The archive name uses the row extrema. They are never evidence of
            # complete statement coverage.
            processed = archive_file(
                self.processed_dir, None, None, path.name, min(dates), max(dates)
            )
            check_archive_destination(processed)
            check_archive_destination(review)
            if snapshot(path) != identity:
                log(f"intake.changed file={label}")
                return
        except ArchiveError as error:
            self._mark_failure(path, classify_error(error))
            return
        except Exception as error:
            self._archive(path, rejected, identity, classify_error(error))
            log_sensitive(
                f"Statement preparation failed: {type(error).__name__}: {error}"
            )
            return

        import_id = None
        try:
            result = reconcile_local_import(
                self.engine, statement.evidence, statement.observations
            )
            import_id = result.import_id
            uncertain = sum(row.outcome is Outcome.REVIEW for row in result.rows)
            delivered = 0
            requested = set()
            unresolved = set()
            unreachable = False
            blocked = False
            for row in result.rows:
                canonical = row.canonical_id
                if canonical is None or canonical in requested:
                    continue
                requested.add(canonical)
                prior = provenance.get_delivery(self.engine, canonical)
                if prior is not None:
                    if prior.sure_account_id != self.route.binding.sure_account_id:
                        unresolved.add(canonical)
                        continue
                    if prior.state == DeliveryState.SUCCEEDED:
                        continue
                    if (
                        prior.state != DeliveryState.FAILED
                        or prior.last_error_code not in _PROVEN_NOT_WRITTEN
                    ):
                        unresolved.add(canonical)
                        continue
                outcome = deliver_canonical(
                    self.engine,
                    self.client,
                    canonical,
                    self.route.binding.sure_account_id,
                    text=DeliveryText(statement.display[row.row_id]),
                )
                if outcome.status is DeliveryStatus.DELIVERED:
                    delivered += 1
                else:
                    unresolved.add(canonical)
                    if outcome.code == delivery_failed(f"{SURE_API_ERROR}:connection"):
                        # Preserve the remaining canonical rows for replay after
                        # Sure returns, not another retry cycle per row.
                        unreachable = True
                        break
                    if outcome.status is DeliveryStatus.REFUSED and (
                        outcome.code == SURE_IDEMPOTENCY_NOT_CONFIRMED
                    ):
                        # Refused before any delivery row or request: Sure
                        # received nothing, and the verdict is per client, so
                        # every remaining row would be refused (and re-probe)
                        # identically. Stop; the canonical rows stay
                        # undelivered and replay once support is confirmed.
                        blocked = True
                        break
            # Recovery only looks up pending/ambiguous sends. A refusal wrote
            # nothing and a probe that cannot confirm the contract (or a
            # concurrent bootstrap in flight) cannot make a lookup useful.
            if unresolved and not unreachable and not blocked:
                self._recover(timedelta(0))
                unresolved = {
                    canonical
                    for canonical in unresolved
                    if not self._confirmed_for_route(canonical)
                }
            log(
                f"import.completed file={label} replay={result.replayed} "
                f"delivered={delivered} review={uncertain} unresolved={len(unresolved)}"
                + (f" error={SURE_IDEMPOTENCY_NOT_CONFIRMED}" if blocked else "")
                + (f" error={SURE_API_ERROR}:connection" if unreachable else "")
            )
            code = (
                SURE_IDEMPOTENCY_NOT_CONFIRMED
                if blocked
                else f"{SURE_API_ERROR}:connection"
                if unreachable
                else IMPORT_NEEDS_REVIEW
                if uncertain or unresolved
                else None
            )
            self._record_delivery_result(result.import_id, code)
            if code is not None:
                self._archive(path, review, identity, code)
            else:
                self._archive(path, processed, identity)
        except Exception as error:
            # Local state or a remote delivery may already have committed.
            # Keep the original available for review, not a blind resend.
            log_sensitive(f"Import interrupted: {type(error).__name__}: {error}")
            if import_id is not None:
                self._record_delivery_result(import_id, IMPORT_NEEDS_REVIEW)
            self._archive(path, review, identity, IMPORT_NEEDS_REVIEW)

    def _record_delivery_result(self, import_id, code):
        """Durably note what delivery achieved; never fail the archive step."""
        try:
            provenance.record_delivery_result(self.engine, import_id, code)
        except Exception as error:
            log_sensitive(f"Delivery result not recorded: {type(error).__name__}")

    def _confirmed_for_route(self, canonical):
        row = provenance.get_delivery(self.engine, canonical)
        return (
            row is not None
            and row.state == DeliveryState.SUCCEEDED
            and row.sure_account_id == self.route.binding.sure_account_id
        )

    def _mark_failure(self, path, code):
        log(f"import.failed file={file_label(path.name)} error={code}")
        self.stats.on_failure(path.name, code, self.stats_path)

    def _archive(self, path, destination, identity, code=None):
        try:
            move(path, destination, expected_identity=identity)
        except ArchiveError as error:
            self._mark_failure(path, classify_error(error))
            return
        if code is None:
            self.stats.on_success(path.name, self.stats_path)
        else:
            self._mark_failure(path, code)
