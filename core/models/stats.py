from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import List

from core.helpers.errors import classify_error, sanitize_stored_error
from core.helpers.file import read_json, write_json
from core.helpers.labels import (  # noqa: F401 - re-exported
    LEGACY_FILE,
    file_label,
    sanitize_stored_file_label,
)
from core.helpers.logger import log


def _sanitize_count(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


@dataclass
class Metric:
    processed: int = 0
    success: int = 0
    failed: int = 0


@dataclass
class Account:
    bank_name: str = "Unknown Bank"
    account_name: str = "Unnamed Account"
    account_num: str | None = None
    last_transaction: datetime | None = "-"
    last_sync: datetime | None = "-"


@dataclass
class AppStats:
    metrics: Metric = field(default_factory=Metric)
    accounts: List[Account] = field(default_factory=list)
    last_file: str = "-"
    last_error: str = "-"
    # Statements currently waiting in the inbox because they never became
    # ready (a gauge, not a cumulative count; reset when the worker starts).
    deferred: int = 0

    @classmethod
    def load(cls, file_path: str, valid_mappings: dict | None = None) -> "AppStats":
        stats_data = read_json(file_path) or {}

        # metrics
        raw_metrics = stats_data.get("metrics", {})
        metric_obj = Metric(
            processed=raw_metrics.get("processed", 0),
            success=raw_metrics.get("success", 0),
            failed=raw_metrics.get("failed", 0),
        )

        # accounts
        raw_accounts = stats_data.get("accounts", [])
        accounts: List[Account] = []

        if valid_mappings is not None:
            historical_map = {}
            if isinstance(raw_accounts, list):
                for acc in raw_accounts:
                    if isinstance(acc, dict) and acc.get("account_num"):
                        historical_map[acc.get("account_num")] = acc

            for ofx_key, mapping in valid_mappings.items():
                account_num = "xxxx"

                if ":" in ofx_key:
                    parts = ofx_key.split(":", 1)
                    raw_num = parts[1] if parts[1] else ""
                    account_num += raw_num[-4:] if len(raw_num) >= 4 else raw_num
                else:
                    account_num += ofx_key[-4:] if len(ofx_key) >= 4 else ofx_key

                account_obj = Account(
                    bank_name=mapping.bank_name or "Unknown Bank",
                    account_name=mapping.account_name or "Unnamed Account",
                    account_num=account_num,
                )

                accounts.append(account_obj)
        else:
            for acc in raw_accounts:
                accounts.append(
                    Account(
                        bank_name=acc.get("bank_name", "Unknown Bank"),
                        account_name=acc.get("account_name", "Unnamed Account"),
                        account_num=acc.get("account_num"),
                        last_transaction=acc.get("last_transaction", "-"),
                        last_sync=acc.get("last_sync", "-"),
                    )
                )

        return cls(
            metrics=metric_obj,
            accounts=accounts,
            # Older versions stored raw file names and exception text: keep
            # only values matching the strict label / error-code grammars.
            last_file=sanitize_stored_file_label(stats_data.get("last_file", "-")),
            last_error=sanitize_stored_error(stats_data.get("last_error", "-")),
            deferred=_sanitize_count(stats_data.get("deferred", 0)),
        )

    def on_success(self, file_name: str, file_path: str):
        self.metrics.processed += 1
        self.metrics.success += 1
        self.last_file = file_label(file_name)
        self.last_error = "-"
        self.save(file_path)

    def on_failure(self, file_name: str, error, file_path: str):
        """Record a failed file.

        ``error`` should be a safe category string from
        ``core.helpers.errors.classify_error`` (e.g. ``parse_error`` or
        ``sure_api_error:500``). If an exception is passed it is classified
        here: raw exception text (API URLs with payees/amounts in the query,
        account numbers) is never stored, because stats.json is served by
        the dashboard at /api/stats.
        """
        self.metrics.processed += 1
        self.metrics.failed += 1
        self.last_file = file_label(file_name)
        category = error if isinstance(error, str) else classify_error(error)
        self.last_error = sanitize_stored_error(category)
        self.save(file_path)

    def set_deferred(self, count: int, file_path: str):
        """Record how many inbox statements are deferred; save only on change."""
        count = _sanitize_count(count)
        if count == self.deferred:
            return
        self.deferred = count
        self.save(file_path)

    def save(self, file_path: str):
        data = asdict(self)
        # Validate again at the write boundary, whoever set these fields.
        data["last_file"] = sanitize_stored_file_label(self.last_file)
        data["last_error"] = sanitize_stored_error(self.last_error)
        data["deferred"] = _sanitize_count(self.deferred)
        try:
            write_json(file_path, data)
        except Exception as error:
            # Stats are best-effort. save() often runs inside the worker's
            # failure handler, so re-raising would chain the original
            # (possibly sensitive) exception into a traceback and stop the
            # watcher. Log a fixed event without the path; write_json already
            # sent the details to log_sensitive().
            log(f"stats.write_failed error={type(error).__name__}")
            return False
        return True
