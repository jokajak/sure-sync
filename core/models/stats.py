import hashlib
import hmac
import os
import re
import secrets
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import List

from core.helpers.errors import classify_error, sanitize_stored_error
from core.helpers.file import read_json, write_json

# ``last_file`` is served by the dashboard, and statement file names often
# contain names, amounts and account numbers. Only a label made of a known
# format and an opaque ID is stored: ``<format>#<8 hex>``, e.g. ``ofx#3f9a2c1b``.
# The ID is an HMAC of the file name under a random per-process key, so it is
# stable within one worker run (repeated files get the same label) but cannot
# be reversed or brute-forced from short names, and is unlinkable across runs.
FILE_FORMATS = ("ofx", "qfx", "qbo", "csv")
UNKNOWN_FORMAT = "file"
LEGACY_FILE = "legacy_file"
_FILE_LABEL_RE = re.compile(
    r"(?:%s)#[0-9a-f]{8}" % "|".join(FILE_FORMATS + (UNKNOWN_FORMAT,))
)
_LABEL_KEY = secrets.token_bytes(32)


def file_label(file_name) -> str:
    """Return the safe ``<format>#<id>`` label for ``file_name``."""
    if file_name is None or file_name == "" or file_name == "-":
        return "-"
    name = str(file_name)
    ext = os.path.splitext(name)[1].lower().lstrip(".")
    fmt = ext if ext in FILE_FORMATS else UNKNOWN_FORMAT
    digest = hmac.new(_LABEL_KEY, name.encode("utf-8", "replace"), hashlib.sha256)
    return f"{fmt}#{digest.hexdigest()[:8]}"


def sanitize_stored_file_label(value) -> str:
    """Validate a ``last_file`` value before storing or serving it.

    Anything that is not ``-`` or a strict ``<format>#<8 hex>`` label (e.g. a
    raw file name written by an older release) becomes ``legacy_file``.
    """
    if value is None or value == "" or value == "-":
        return "-"
    if isinstance(value, str) and _FILE_LABEL_RE.fullmatch(value):
        return value
    return LEGACY_FILE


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

    def save(self, file_path: str):
        data = asdict(self)
        # Validate again at the write boundary, whoever set these fields.
        data["last_file"] = sanitize_stored_file_label(self.last_file)
        data["last_error"] = sanitize_stored_error(self.last_error)
        write_json(file_path, data)
