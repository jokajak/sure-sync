import re
import threading
import time
from datetime import date, timedelta
from email.utils import parsedate_to_datetime

import requests
from urllib3.exceptions import NewConnectionError

from core.helpers.errors import (
    DELIVERY_AMBIGUOUS,
    DELIVERY_CREATED,
    DELIVERY_EXISTING,
    INVALID_TRANSACTION,
    SURE_API_ERROR,
    SURE_IDEMPOTENCY_NOT_CONFIRMED,
    SURE_IDEMPOTENCY_UNSUPPORTED,
    SURE_REPLAY_MISMATCH,
    delivery_failed,
    delivery_review,
)
from core.helpers.logger import log, log_sensitive
from core.helpers.redact import mask_account
from core.models.creation_result import (
    AMBIGUOUS,
    CREATED,
    DUPLICATE,
    EXISTING,
    FAILED,
    INVALID,
    LEGACY_OPPOSITE_SIGN_MESSAGE,
    REVIEW,
    REVIEW_NEEDED,
    CreationResult,
)
from core.models.delivery_result import (
    LOOKUP_ABSENT,
    LOOKUP_FOUND,
    LOOKUP_MISMATCH,
    LOOKUP_UNKNOWN,
    DeliveryResult,
    LookupResult,
)
from core.models.transaction import Transaction
from core.money import (
    EXPENSE,
    INCOME,
    AmountError,
    amounts_match,
    parse_decimal,
    parse_localized_amount,
    sure_entry_amount_from_payload,
    to_api_string,
    to_sure_entry_amount,
    validate_sure_amount,
)

# Fixed Sure ``source`` namespace for every idempotent write (#7). Sure looks
# entries up by (account, source, external_id), so this must never change,
# and must never be "api" (Sure's default, shared with every other API
# client) or a provider name (plaid, simplefin, ...), which Sure's own
# pending/posted logic is scoped by.
SURE_SOURCE = "sure_sync"

# Keys a transaction in GET /transactions must carry for idempotent delivery.
# Sure's _transaction.json.jbuilder emits these keys even when the value is
# null, so their absence means the server predates the contract.
IDEMPOTENCY_PROBE_KEYS = ("external_id", "source", "amount_decimal")

LOOKUP_WINDOW_DAYS = 7
LOOKUP_MAX_PAGES = 50

# Retry reason (a fixed word, safe for the default log). Only an outcome that
# proves the request never reached the server is retried: a failure to
# connect. A 429 is not proof: RFC 6585 says nothing about where or when the
# request was rejected, and an intermediary on a configurable origin may have
# forwarded the write first.
RETRY_CONNECT = "connect"

# Retry-After delta-seconds: ASCII digits only (str.isdigit() would also
# accept e.g. Arabic-Indic digits). Longer values are treated as "too long"
# without converting them (int() refuses very long digit strings).
_RETRY_AFTER_SECONDS_RE = re.compile(r"[0-9]+")
_RETRY_AFTER_MAX_DIGITS = 12


def _parse_retry_after(value, now: float):
    """Seconds to wait from a ``Retry-After`` header, or None.

    Accepts only an ASCII integer number of seconds or a valid HTTP date (a
    past date means 0). Anything else is treated as absent. Never raises.
    """
    try:
        if not isinstance(value, str):
            return None
        text = value.strip()
        if not text:
            return None
        if _RETRY_AFTER_SECONDS_RE.fullmatch(text):
            if len(text) > _RETRY_AFTER_MAX_DIGITS:
                return float("inf")
            return float(int(text))
        when = parsedate_to_datetime(text)
        if when is None or when.tzinfo is None:
            return None
        return max(0.0, when.timestamp() - now)
    except Exception:  # a malformed header must never raise
        return None


def _never_sent(error) -> bool:
    """True only if ``error`` proves the request never reached the server.

    A connect timeout, or a connection that could not be established
    (urllib3 ``NewConnectionError``, which covers DNS failures). A reset or
    read timeout after connecting may follow a committed write.
    """
    if isinstance(error, requests.exceptions.ConnectTimeout):
        return True
    if isinstance(error, requests.exceptions.ProxyError):
        return False
    if isinstance(error, requests.ConnectionError) and error.args:
        reason = getattr(error.args[0], "reason", None)
        return isinstance(reason, NewConnectionError)
    return False


def _expected_entry_amount(transaction: Transaction):
    """The entry amount Sure stores for ``transaction``.

    Mirrors ``calculate_signed_amount`` in Sure's API controller: income and
    inflow become negative, expense and outflow positive, anything else is
    stored as sent. ``amount_decimal`` uses the same convention.
    """
    amount = parse_decimal(transaction.amount)
    nature = str(transaction.nature or "").lower()
    if nature in (INCOME, "inflow"):
        return amount.copy_abs().copy_negate()
    if nature in (EXPENSE, "outflow"):
        return amount.copy_abs()
    return amount


# Statuses Sure's create endpoint produces only before anything is written,
# with the ``error`` code it renders for each (we-promise/sure main,
# app/controllers/api/v1/{base,transactions}_controller.rb):
#
# 401 "unauthorized": before_action authenticate_request! (base :50, :78-82,
#     render_unauthorized :199-202, API-key path :135-146). A DoorkeeperError
#     raised inside create is caught by create's own catch-all (a 500).
# 403 "insufficient_scope": before_action ensure_write_scope
#     (transactions :14, :306-308; base authorize_scope! :223-244).
# 422 "validation_failed": every 422 in create returns before @entry.save,
#     or after it returned false (rolled back): transactions :73-80, :82-89,
#     :97-101, :115-119; the set_user_modified before_action via
#     InvalidFilterError (transactions :20, :323-325; base :67, :332-334);
#     and an external_id held by a non-transaction entry (:480-487, reached
#     from the lookup at :93 or after a RecordNotUnique rollback at
#     :122-124, i.e. never for an entry this request saved). Nothing after a
#     successful save renders a 422: errors there hit the catch-all rescue
#     (:128-135), a 500.
#
# Not listed, so ambiguous: 404 (the account lookup at :91 raises
# RecordNotFound inside create, where the catch-all turns it into a 500, so a
# 404 does not come from this action) and 400 (ParameterMissing is only
# raised inside create, also a 500). 429 is ambiguous by policy (_attempt).
SURE_NO_WRITE_ERRORS = {
    401: "unauthorized",
    403: "insufficient_scope",
    422: "validation_failed",
}


def _is_sure_no_write_error(response) -> bool:
    """True only for a SURE_NO_WRITE_ERRORS status with Sure's own error body.

    The body must be a JSON object, sent as ``application/json``, whose
    ``error`` is the code Sure renders for that status, so an intermediary's
    page with the same status is not taken as evidence.
    """
    expected = SURE_NO_WRITE_ERRORS.get(response.status_code)
    if expected is None:
        return False
    content_type = response.headers.get("Content-Type", "")
    if content_type.split(";", 1)[0].strip().lower() != "application/json":
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("error") == expected


def _evidence_mismatches(payload: dict, transaction: Transaction) -> list[str]:
    """Names of the fixed fields whose returned value differs from the request.

    Compares the account, and the fields fixed at creation: date, currency
    (only when one was sent; otherwise Sure picks the family currency) and
    the signed ``amount_decimal``. Returns fixed words only.
    """
    mismatched = []

    account = payload.get("account")
    account_id = account.get("id") if isinstance(account, dict) else None
    if not isinstance(account_id, str) or (
        account_id.strip().lower() != str(transaction.account_id).strip().lower()
    ):
        mismatched.append("account")

    expected_date = transaction.date
    if hasattr(expected_date, "isoformat"):
        expected_date = expected_date.isoformat()
    if payload.get("date") != expected_date:
        mismatched.append("date")

    if transaction.currency:
        currency = payload.get("currency")
        if not isinstance(currency, str) or (
            currency.strip().upper() != transaction.currency.strip().upper()
        ):
            mismatched.append("currency")

    try:
        returned = parse_decimal(payload.get("amount_decimal"))
        if returned != _expected_entry_amount(transaction):
            mismatched.append("amount")
    except AmountError:
        mismatched.append("amount")

    return mismatched


GATE_SUPPORTED = "supported"
GATE_BOOTSTRAP = "bootstrap"
GATE_REFUSED = "refused"


class IdempotencyGate:
    """Result of ``TransactionsClient.idempotency_gate()``; a context manager.

    A bootstrap gate owns the client's single bootstrap slot. Leaving the
    ``with`` block without having sent the write frees the slot unspent.
    """

    def __init__(self, client, mode, reason=None):
        self._client = client
        self.mode = mode
        self.reason = reason
        self._open = mode == GATE_BOOTSTRAP

    def _finish(self, spent: bool):
        if self._open:
            self._open = False
            self._client._release_bootstrap(spent)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self._finish(spent=False)
        return False


class _BorrowedGate:
    """Lets a caller-owned gate be used in a ``with`` without closing it."""

    def __init__(self, gate):
        self._gate = gate

    def __enter__(self):
        return self._gate

    def __exit__(self, *_exc):
        return False


class TransactionsClient:
    def __init__(self, base_client, sleep=None, clock=None):
        self.base = base_client
        # Injectable for tests: sleep(seconds) and clock() -> epoch seconds.
        self._sleep = sleep or time.sleep
        self._clock = clock or time.time
        # Cached idempotency verdict (None = not yet established).
        self._idempotency_supported = None
        self._probe_lock = threading.Lock()
        # Bootstrap write (#96): guarded by _probe_lock.
        self._bootstrap_in_flight = False
        self._bootstrap_spent = False

    def list(self, params=None):
        return self.base.get("/transactions", params=params)

    def list_all(self, params=None):
        params = params or {}

        page = 1
        per_page = params.get("per_page", 100)

        all_transactions = []

        while True:
            params["page"] = page
            params["per_page"] = per_page

            response = self.list(params=params)
            transactions = response.get("transactions", [])
            all_transactions.extend(transactions)

            if len(transactions) < per_page:
                break

            page += 1

        return all_transactions

    def parse_amount(self, amount_str):
        # Last-resort parser for Sure's localized "amount" string; returns a
        # Decimal (or None). Prefer amount_decimal / signed_amount_cents.
        # Example: "$1,234.56" -> Decimal("1234.56"), "1.234,56 €" -> Decimal("1234.56")
        return parse_localized_amount(amount_str)

    def list_transactions_by_date(
        self, from_date, to_date, account_ids=None, transaction_type=None
    ):
        params = {
            "start_date": from_date.strftime("%Y-%m-%d"),
            "end_date": to_date.strftime("%Y-%m-%d"),
            "per_page": 100,
        }

        if account_ids:
            params["account_ids[]"] = account_ids

        if transaction_type:
            params["type"] = transaction_type

        return self.list_all(params=params)

    def exists(self, transaction: Transaction) -> bool:
        """Whether Sure already has this transaction with the same direction."""
        # Signed amount in Sure's entry convention (positive = outflow).
        amount = to_sure_entry_amount(transaction.amount, transaction.nature)
        return self._find_match(transaction, amount, transaction.nature)

    def legacy_opposite_sign_candidate(self, transaction: Transaction) -> bool:
        """Whether Sure has this transaction with the *opposite* direction.

        Releases before #3 took the direction from TRNTYPE instead of the
        sign of TRNAMT, so e.g. a DEP of +100.10 was posted as a 100.10
        expense. Such a row is invisible to exists(), and posting again would
        double-count the money, so it has to be reviewed instead.
        """
        amount = to_sure_entry_amount(transaction.amount, transaction.nature)
        if amount.is_zero():
            return False  # a zero amount has no direction to get wrong
        opposite = EXPENSE if transaction.nature == INCOME else INCOME
        return self._find_match(transaction, amount.copy_negate(), opposite)

    def _find_match(self, transaction: Transaction, amount, nature) -> bool:
        amount_str = to_api_string(amount)

        params = {
            "account_id": transaction.account_id,
            "start_date": transaction.date,
            "end_date": transaction.date,
            # Strings, not floats: Sure parses these filters as decimals.
            "min_amount": amount_str,
            "max_amount": amount_str,
            "per_page": 100,
        }

        # Sure's type filter is strict (income: amount < 0, expense: amount > 0),
        # so a zero amount would never match it.
        if not amount.is_zero():
            params["type"] = nature

        if transaction.name:
            params["search"] = transaction.name

        def normalize_name(name):
            return (name or "").strip().lower()

        def normalize_currency(currency):
            return (currency or "").strip().upper()

        page = 1
        while True:
            params["page"] = page
            response = self.list(params=params)
            transactions = response.get("transactions", [])

            for existing in transactions:
                existing_amount, precision = sure_entry_amount_from_payload(existing)

                if (
                    normalize_name(existing.get("name"))
                    == normalize_name(transaction.name)
                    and normalize_currency(existing.get("currency"))
                    == normalize_currency(transaction.currency)
                    and amounts_match(
                        amount, existing_amount, precision, transaction.currency
                    )
                ):
                    return True

            if len(transactions) < params["per_page"]:
                break

            page += 1
        return False

    def create(self, transaction: Transaction) -> CreationResult:
        required = [
            transaction.account_id,
            transaction.date,
            transaction.amount,
            transaction.name,
        ]
        # An amount of 0 is valid; only None / blank values count as missing.
        if any(
            value is None or (isinstance(value, str) and not value.strip())
            for value in required
        ):
            missing = [
                n
                for n, v in zip(
                    ("account_id", "date", "amount", "name"), required, strict=True
                )
                if v is None or (isinstance(v, str) and not v.strip())
            ]
            log(f"txn.invalid missing={','.join(missing)}")
            log_sensitive(f"Missing required transaction fields: {required}")
            return CreationResult(
                is_successful=False,
                is_duplicate=False,
                message="Missing required transaction fields",
                status=INVALID,
            )
            # raise ValueError("Missing required transaction fields")

        try:
            validate_sure_amount(transaction.amount)
        except AmountError as e:
            # The AmountError text quotes the amount: sensitive log only.
            log("txn.invalid reason=amount")
            log_sensitive(f"Unsupported transaction amount: {e}")
            return CreationResult(
                is_successful=False, is_duplicate=False, message=str(e), status=INVALID
            )

        # checking if the transaction exists
        if self.exists(transaction):
            # Default log: event code + masked account only. Payee, amount
            # and date are written only with LOG_SENSITIVE=true.
            log(f"txn.duplicate account={mask_account(transaction.account_id)}")
            log_sensitive(
                f"[DUPLICATE] Transaction skipped | "
                f"Account: {transaction.account_id} | "
                f"Date: {transaction.date} | "
                f"Amount: {to_api_string(transaction.amount)} {transaction.currency} | "
                f"Name: {transaction.name} | "
                f"Nature: {transaction.nature}"
            )

            return CreationResult(
                is_successful=True,
                is_duplicate=True,
                message="Duplicate transaction",
                status=DUPLICATE,
            )

        if self.legacy_opposite_sign_candidate(transaction):
            # Do not post and do not touch the remote row. Default log: event
            # code + masked account only; the date only with LOG_SENSITIVE.
            log(f"txn.review account={mask_account(transaction.account_id)}")
            log_sensitive(
                f"[REVIEW] Transaction not sent, legacy opposite-sign candidate | "
                f"Account: {transaction.account_id} | "
                f"Date: {transaction.date}"
            )
            return CreationResult(
                is_successful=False,
                is_duplicate=False,
                message=LEGACY_OPPOSITE_SIGN_MESSAGE,
                status=REVIEW_NEEDED,
            )

        payload = {"transaction": transaction.to_json()}
        log_sensitive(
            f"[CREATE] Creating transaction | "
            f"Account: {transaction.account_id} | "
            f"Date: {transaction.date} | "
            f"Amount: {to_api_string(transaction.amount)} {transaction.currency} | "
            f"Name: {transaction.name} | "
            f"Nature: {transaction.nature}"
        )

        response = self.base.post("/transactions", json=payload)
        log(f"txn.create ok account={mask_account(transaction.account_id)}")
        log_sensitive(f"Transaction created: {response}")
        # return response.get("transaction", response)
        return CreationResult(
            is_successful=True,
            is_duplicate=False,
            message="Transaction created successfully",
            status=CREATED,
        )

    # -- Idempotent delivery (#7) -------------------------------------------
    #
    # See docs/sure-delivery.md for the Sure contract these rely on. The
    # worker still uses create(); nothing here is wired into it yet.

    def supports_idempotency(self, refresh: bool = False) -> bool:
        """Whether this Sure server exposes the ``source``/``external_id`` contract.

        Fails closed: anything other than positive evidence returns False.
        A definite verdict (a transaction was inspected) is cached for the
        lifetime of this client; errors and an empty list are not cached, so
        a later call probes again. This is a field-shape check only: it is
        never a reason to re-send a write whose outcome is unknown. It never
        grants a bootstrap write; see ``idempotency_gate``.
        """
        with self._probe_lock:
            if self._idempotency_supported is not None and not refresh:
                return self._idempotency_supported
            supported, reason, _definite = self._probe_locked()
            self._log_probe(supported, reason)
            return supported

    def _probe_locked(self):
        """Probe and cache a definite verdict. Caller holds ``_probe_lock``."""
        supported, reason, definite = self._probe_idempotency()
        if definite:
            self._idempotency_supported = supported
        return supported, reason, definite

    @staticmethod
    def _log_probe(supported, reason, suffix=""):
        verdict = "supported" if supported else "unsupported"
        log(f"txn.probe idempotency={verdict} reason={reason}{suffix}")

    def idempotency_gate(self) -> "IdempotencyGate":
        """Decide whether a keyed write may be sent: a context manager.

        ``gate.mode`` is ``GATE_SUPPORTED`` (probe confirmed), ``GATE_BOOTSTRAP``
        (the family is empty, so this one write may go out to establish
        support) or ``GATE_REFUSED``. A bootstrap gate holds the client's only
        bootstrap slot until the write has been sent and settled, or the
        ``with`` block exits without sending (the slot is then free again).
        Pass the gate to ``deliver_with_retry`` / ``create_idempotent``.
        """
        return IdempotencyGate(self, *self._acquire_gate())

    def _acquire_gate(self):
        with self._probe_lock:
            cached = self._idempotency_supported
            if cached is not None:
                return (GATE_SUPPORTED if cached else GATE_REFUSED), None
            if self._bootstrap_in_flight:
                # Someone else's bootstrap decides this; refused as before.
                return GATE_REFUSED, None
            supported, reason, _definite = self._probe_locked()
            if supported:
                self._log_probe(True, reason)
                return GATE_SUPPORTED, None
            # Only a probe that proved the family empty may bootstrap. Every
            # other reason (missing_keys, malformed, error, ...) stays refused.
            if reason == "empty" and not self._bootstrap_spent:
                self._bootstrap_in_flight = True
                log("txn.probe idempotency=bootstrap reason=empty")
                return GATE_BOOTSTRAP, reason
            self._log_probe(False, reason)
            return GATE_REFUSED, reason

    def _release_bootstrap(self, spent: bool):
        with self._probe_lock:
            self._bootstrap_in_flight = False
            if spent:
                self._bootstrap_spent = True

    def _settle_bootstrap(self, result: CreationResult) -> CreationResult:
        """Re-probe after the bootstrap write created an entry.

        The family now has a row, so the verdict is definite. If the server
        does not expose the contract it ignored the key (the entry may not be
        deduplicated): the probe is revoked and the result becomes review.
        """
        with self._probe_lock:
            supported, reason, definite = self._probe_locked()
            self._log_probe(supported, reason, " after=bootstrap")
        if supported or not definite:
            # An unconfirmed re-probe (error) is left uncached; the spent
            # slot still forbids a second bootstrap.
            return result
        self._idempotency_supported = False
        return _review(SURE_IDEMPOTENCY_UNSUPPORTED, result.remote_id, ())

    def _attempt_gated(self, transaction, external_id, gate):
        """``_attempt``, except a bootstrap write: one attempt, then settled."""
        if gate.mode != GATE_BOOTSTRAP:
            return self._attempt(transaction, external_id)
        # Anything that may have reached the server spends the bootstrap.
        spent = True
        try:
            result, _retry = self._attempt(transaction, external_id)
            if result.status in (CREATED, EXISTING):
                result = self._settle_bootstrap(result)
            elif result.status == FAILED:
                spent = False  # proven no-write: a later bootstrap may retry
            return result, None
        finally:
            gate._finish(spent)

    def _probe_idempotency(self):
        """Return ``(supported, reason, definite)``; ``reason`` is a fixed word."""
        try:
            # No redirects: the API key stays on the configured origin.
            response = self.base.get_response("/transactions", params={"per_page": 1})
        except requests.RequestException as e:
            log_sensitive(f"Idempotency probe request failed: {e}")
            return False, "error", False
        if response.status_code != 200:
            return False, "error", False
        try:
            payload = response.json()
        except ValueError:
            return False, "malformed", False
        if not isinstance(payload, dict):
            return False, "malformed", False
        transactions = payload.get("transactions")
        if not isinstance(transactions, list):
            return False, "malformed", False
        if not transactions:
            # No row to inspect: nothing proves support either way.
            return False, "empty", False
        sample = transactions[0]
        if not isinstance(sample, dict):
            return False, "malformed", False
        if any(key not in sample for key in IDEMPOTENCY_PROBE_KEYS):
            return False, "missing_keys", True
        for key in ("external_id", "source"):
            if sample[key] is not None and not isinstance(sample[key], str):
                return False, "malformed", True
        amount = sample["amount_decimal"]
        if not isinstance(amount, str):
            return False, "amount_not_fixed_point", True
        try:
            parse_decimal(amount)
        except AmountError:
            return False, "amount_not_fixed_point", True
        return True, "ok", True

    @staticmethod
    def _invalid_reason(transaction: Transaction, external_id) -> str | None:
        """A fixed word if the transaction cannot be sent, else None."""
        # Sure treats a blank external_id as "no idempotency key" and would
        # create a new entry on every request; surrounding whitespace would
        # make two spellings of one key.
        if (
            not isinstance(external_id, str)
            or not external_id.strip()
            or external_id != external_id.strip()
        ):
            return "external_id"
        for value in (
            transaction.account_id,
            transaction.date,
            transaction.amount,
            transaction.name,
        ):
            if value is None or (isinstance(value, str) and not value.strip()):
                return "missing"
        try:
            validate_sure_amount(transaction.amount)
        except AmountError:
            return "amount"
        return None

    @staticmethod
    def _log_sensitive_delivery(transaction, external_id):
        log_sensitive(
            f"[DELIVER] Account: {transaction.account_id} | "
            f"External ID: {external_id} | "
            f"Date: {transaction.date} | "
            f"Amount: {to_api_string(transaction.amount)} {transaction.currency} | "
            f"Name: {transaction.name} | "
            f"Nature: {transaction.nature}"
        )

    def _attempt(self, transaction: Transaction, external_id: str):
        """Send one idempotent create.

        Returns ``(result, retry_reason)``. ``retry_reason`` is set only when
        the request provably never reached the server (a connect failure).
        """
        body = transaction.to_json()
        body["external_id"] = external_id
        body["source"] = SURE_SOURCE
        self._log_sensitive_delivery(transaction, external_id)

        try:
            # No redirects: the API key and the write stay on this origin.
            response = self.base.post_response(
                "/transactions", json={"transaction": body}
            )
        except requests.RequestException as e:
            log_sensitive(f"Idempotent create request failed: {e}")
            if _never_sent(e):
                return _failed(f"{SURE_API_ERROR}:connection"), RETRY_CONNECT
            if isinstance(e, requests.Timeout):
                return _ambiguous(f"{SURE_API_ERROR}:timeout"), None
            if isinstance(e, requests.ConnectionError):
                return _ambiguous(f"{SURE_API_ERROR}:connection"), None
            return _ambiguous(SURE_API_ERROR), None

        status = response.status_code
        code = f"{SURE_API_ERROR}:{status}"
        if status == 429:
            # Rate limited, but nothing proves where or when: an intermediary
            # may have forwarded the write first. Never re-POSTed; the
            # Retry-After delay is kept for a read-only reconciliation check.
            result = _ambiguous(code)
            result.retry_after_seconds = _parse_retry_after(
                response.headers.get("Retry-After"), self._clock()
            )
            return result, None
        if 300 <= status <= 399:
            # Not followed, so nothing is forwarded, but the origin may have
            # processed the POST before redirecting (e.g. 303 See Other).
            return _ambiguous(code), None
        if 500 <= status <= 599:
            # Sure's create rescues every error as a 500, including errors
            # raised after the entry was saved: the write may have happened.
            log_sensitive(f"Idempotent create server error {status}: {response.text}")
            return _ambiguous(code), None
        if status not in (200, 201):
            log_sensitive(f"Idempotent create rejected {status}: {response.text}")
            if _is_sure_no_write_error(response):
                return _failed(code), None
            # Anything else may come from an intermediary, or from a path
            # that does not prove nothing was written.
            return _ambiguous(code), None

        try:
            payload = response.json()
        except ValueError:
            payload = None
        # show.json.jbuilder renders the transaction at the top level.
        remote_id = payload.get("id") if isinstance(payload, dict) else None
        if not isinstance(remote_id, str) or not remote_id:
            log_sensitive(f"Idempotent create: unreadable {status} response")
            return _ambiguous(SURE_API_ERROR), None

        if (
            payload.get("external_id") != external_id
            or payload.get("source") != SURE_SOURCE
        ):
            # The server ignored the idempotency params (older Sure drops
            # unpermitted params), so it may have created an entry that is
            # not deduplicated. Stop trusting the probe; a person decides.
            self._idempotency_supported = False
            log_sensitive(
                f"Idempotent create echo mismatch | Remote ID: {remote_id} | "
                f"Sent external_id: {external_id} | "
                f"Got external_id: {payload.get('external_id')} | "
                f"Got source: {payload.get('source')}"
            )
            return _review(SURE_IDEMPOTENCY_UNSUPPORTED, remote_id, ()), None

        mismatched = _evidence_mismatches(payload, transaction)
        if mismatched:
            # Same key, different account or creation-time fields: either the
            # key was reused or the entry was edited in Sure. Not delivered.
            log_sensitive(
                f"Idempotent create {status} evidence mismatch | "
                f"Remote ID: {remote_id} | Fields: {','.join(mismatched)} | "
                f"Got account: {payload.get('account')} | "
                f"Got date: {payload.get('date')} | "
                f"Got currency: {payload.get('currency')} | "
                f"Got amount_decimal: {payload.get('amount_decimal')}"
            )
            return _review(SURE_REPLAY_MISMATCH, remote_id, mismatched), None

        log_sensitive(f"Idempotent create {status} | Remote ID: {remote_id}")
        if status == 201:
            result = CreationResult(
                is_successful=True,
                is_duplicate=False,
                message="Transaction created successfully",
                status=CREATED,
                remote_id=remote_id,
            )
        else:
            result = CreationResult(
                is_successful=True,
                is_duplicate=True,
                message="Transaction already exists",
                status=EXISTING,
                remote_id=remote_id,
            )
        return result, None

    def _preflight(self, transaction: Transaction, external_id, gate):
        """A FAILED CreationResult if nothing may be sent, else None."""
        reason = self._invalid_reason(transaction, external_id)
        if reason is not None:
            log(f"txn.deliver invalid reason={reason}")
            return _failed(INVALID_TRANSACTION, message="Invalid transaction")
        # A bootstrap gate is good for one send only.
        if gate.mode == GATE_REFUSED or (
            gate.mode == GATE_BOOTSTRAP and not gate._open
        ):
            log(f"txn.deliver refused code={SURE_IDEMPOTENCY_NOT_CONFIRMED}")
            return _failed(
                SURE_IDEMPOTENCY_NOT_CONFIRMED,
                message="Sure idempotency support not confirmed",
            )
        return None

    def create_idempotent(
        self, transaction: Transaction, external_id: str, gate=None
    ) -> CreationResult:
        """Create ``transaction`` once per (account, SURE_SOURCE, external_id).

        One request, no retry. ``status`` is CREATED (HTTP 201) or EXISTING
        (HTTP 200: Sure already had it), both only when the response matches
        the request's identity, account, date, currency and amount; REVIEW
        when it does not; AMBIGUOUS when the request may or may not have been
        applied; or FAILED. ``code`` holds a safe error code for the last
        three and ``remote_id`` Sure's transaction id when one was returned.
        Refuses to send anything unless support is confirmed, except for the
        single bootstrap write into an empty family (see ``idempotency_gate``).
        """
        with self._gate_or(gate) as gate:
            refused = self._preflight(transaction, external_id, gate)
            if refused is not None:
                return refused
            result, _reason = self._attempt_gated(transaction, external_id, gate)
            _log_outcome(result, attempt=1)
            return result

    def _gate_or(self, gate):
        """The caller's gate (left open for them), or a fresh one to close."""
        return _BorrowedGate(gate) if gate is not None else self.idempotency_gate()

    def deliver_with_retry(
        self,
        transaction: Transaction,
        external_id: str,
        attempts: int = 3,
        backoff=1.0,
        sleep=None,
        gate=None,
    ) -> DeliveryResult:
        """Deliver, retrying only requests that never reached Sure.

        Retried (same ``external_id``, up to ``attempts`` POSTs): a connect
        failure only. Everything else is terminal. A read timeout, a
        connection lost after connecting, a 429, any 5xx and an unusable 2xx
        end the delivery as ``ambiguous`` with no further POST: the probe only
        shows the fields exist, not that a re-POST would be deduplicated.
        For a 429 the parsed ``Retry-After`` is returned as
        ``retry_after_seconds`` for a later read-only check.

        ``backoff`` is the base delay in seconds (doubled per retry) or a
        callable ``attempt -> seconds``. ``sleep`` overrides the client's for
        this call. ``gate`` is an ``idempotency_gate()`` the caller already
        holds; a bootstrap write is a single attempt with no retry of any kind.
        """
        if attempts < 1:
            raise ValueError("attempts must be at least 1")
        sleep = sleep or self._sleep

        with self._gate_or(gate) as gate:
            return self._deliver_gated(
                transaction, external_id, attempts, backoff, sleep, gate
            )

    def _deliver_gated(self, transaction, external_id, attempts, backoff, sleep, gate):
        refused = self._preflight(transaction, external_id, gate)
        if refused is not None:
            return DeliveryResult(state=delivery_failed(refused.code), attempts=0)
        if gate.mode == GATE_BOOTSTRAP:
            attempts = 1

        results = []
        while True:
            result, retry_reason = self._attempt_gated(transaction, external_id, gate)
            results.append(result)
            if result.status in (CREATED, EXISTING):
                _log_outcome(result, len(results))
                state = (
                    DELIVERY_CREATED if result.status == CREATED else DELIVERY_EXISTING
                )
                return DeliveryResult(
                    state=state, remote_id=result.remote_id, attempts=len(results)
                )
            if retry_reason is None or len(results) >= attempts:
                break
            if callable(backoff):
                delay = backoff(len(results))
            else:
                delay = backoff * 2 ** (len(results) - 1)
            log(f"txn.deliver retry attempt={len(results) + 1} reason={retry_reason}")
            sleep(delay)

        state = final_delivery_state(results)
        kind, _sep, code = state.partition(":")
        detail = f" code={code}" if code else ""
        log(f"txn.deliver {kind}{detail} attempts={len(results)}")
        return DeliveryResult(
            state=state,
            remote_id=results[-1].remote_id,
            attempts=len(results),
            retry_after_seconds=results[-1].retry_after_seconds,
        )

    def find_by_external_id(
        self,
        transaction: Transaction,
        external_id: str,
        window_days: int = LOOKUP_WINDOW_DAYS,
        max_pages: int = LOOKUP_MAX_PAGES,
    ) -> LookupResult:
        """Look up our entry for ``external_id`` in Sure. Read-only: never POSTs.

        Sure's list endpoint has no ``external_id`` filter, so this lists the
        transaction's account between ``date - window_days`` and ``date +
        window_days`` (no name, amount or type filter, so a rename or an
        edited amount is still found) and keeps the rows whose
        ``external_id`` and ``source`` are exactly ours. Fails closed:

        * ``found``: exactly one such row, and it matches the account, date,
          currency and signed amount (the create evidence check);
        * ``mismatch``: one such row that does not match, or more than one
          (``mismatched_fields`` names the fields, or ``duplicate``);
        * ``absent``: every page was read, every row carried the
          ``external_id``/``source`` keys, and none was ours. This is *not*
          proof that nothing was ever written (the entry may have been
          moved outside the window, or a write may still be in flight);
          only an idempotent re-POST with the same key settles that;
        * ``unknown``: anything else (a transport error, a non-200, a
          malformed body, rows without the contract's keys, or more than
          ``max_pages`` pages).
        """
        try:
            day = date.fromisoformat(str(transaction.date))
        except ValueError:
            log("txn.lookup unknown reason=date")
            return LookupResult(status=LOOKUP_UNKNOWN)
        if not isinstance(external_id, str) or not external_id.strip():
            log("txn.lookup unknown reason=external_id")
            return LookupResult(status=LOOKUP_UNKNOWN)
        window = timedelta(days=max(0, int(window_days)))
        params = {
            "account_id": transaction.account_id,
            "start_date": (day - window).isoformat(),
            "end_date": (day + window).isoformat(),
            "per_page": 100,
        }

        ours = []
        page = 1
        while True:
            if page > max_pages:
                log("txn.lookup unknown reason=too_many_pages")
                return LookupResult(status=LOOKUP_UNKNOWN)
            params["page"] = page
            try:
                # No redirects: the API key stays on the configured origin.
                response = self.base.get_response("/transactions", params=params)
            except requests.RequestException as e:
                log_sensitive(f"Lookup request failed: {e}")
                log("txn.lookup unknown reason=error")
                return LookupResult(status=LOOKUP_UNKNOWN)
            if response.status_code != 200:
                log(f"txn.lookup unknown reason=http_{response.status_code}")
                return LookupResult(status=LOOKUP_UNKNOWN)
            try:
                payload = response.json()
            except ValueError:
                payload = None
            transactions = (
                payload.get("transactions") if isinstance(payload, dict) else None
            )
            if not isinstance(transactions, list) or not all(
                isinstance(row, dict) and "external_id" in row and "source" in row
                for row in transactions
            ):
                log("txn.lookup unknown reason=malformed")
                return LookupResult(status=LOOKUP_UNKNOWN)
            ours.extend(
                row
                for row in transactions
                if row.get("external_id") == external_id
                and row.get("source") == SURE_SOURCE
            )
            if len(transactions) < params["per_page"]:
                break
            page += 1

        if not ours:
            log("txn.lookup absent")
            return LookupResult(status=LOOKUP_ABSENT)
        if len(ours) > 1:
            log("txn.lookup mismatch fields=duplicate")
            return LookupResult(
                status=LOOKUP_MISMATCH, mismatched_fields=("duplicate",)
            )
        entry = ours[0]
        remote_id = entry.get("id")
        if not isinstance(remote_id, str) or not remote_id:
            log("txn.lookup unknown reason=malformed")
            return LookupResult(status=LOOKUP_UNKNOWN)
        mismatched = _evidence_mismatches(entry, transaction)
        if mismatched:
            log(f"txn.lookup mismatch fields={','.join(mismatched)}")
            log_sensitive(
                f"Lookup evidence mismatch | Remote ID: {remote_id} | "
                f"Got account: {entry.get('account')} | "
                f"Got date: {entry.get('date')} | "
                f"Got currency: {entry.get('currency')} | "
                f"Got amount_decimal: {entry.get('amount_decimal')}"
            )
            return LookupResult(
                status=LOOKUP_MISMATCH,
                remote_id=remote_id,
                mismatched_fields=tuple(mismatched),
            )
        log("txn.lookup found")
        log_sensitive(f"Lookup found | Remote ID: {remote_id}")
        return LookupResult(status=LOOKUP_FOUND, remote_id=remote_id)


def final_delivery_state(results) -> str:
    """Final delivery state for a sequence of attempt results.

    Ambiguity is sticky: once any attempt may have been applied, no later
    outcome (a 401/403, 404, 422 or review; Sure checks authorization
    and the account before its idempotent lookup) can prove it was not.
    """
    if any(r.status == AMBIGUOUS for r in results):
        return DELIVERY_AMBIGUOUS
    last = results[-1]
    if last.status == CREATED:
        return DELIVERY_CREATED
    if last.status == EXISTING:
        return DELIVERY_EXISTING
    if last.status == REVIEW:
        return delivery_review(last.code)
    return delivery_failed(last.code)


def _log_outcome(result: CreationResult, attempt: int):
    if result.status in (CREATED, EXISTING):
        log(f"txn.deliver {result.status} attempt={attempt}")
    else:
        log(f"txn.deliver {result.status} code={result.code} attempt={attempt}")


def _failed(code, message="Transaction not delivered") -> CreationResult:
    return CreationResult(
        is_successful=False,
        is_duplicate=False,
        message=message,
        status=FAILED,
        code=code,
    )


def _ambiguous(code) -> CreationResult:
    return CreationResult(
        is_successful=False,
        is_duplicate=False,
        message="Delivery outcome unknown",
        status=AMBIGUOUS,
        code=code,
    )


def _review(code, remote_id, fields) -> CreationResult:
    # Default log: the code and the mismatched field names (fixed words).
    log(f"txn.deliver mismatch code={code} fields={','.join(fields) or '-'}")
    return CreationResult(
        is_successful=False,
        is_duplicate=False,
        message="Sure returned a different entry; review needed",
        status=REVIEW,
        code=code,
        remote_id=remote_id,
        mismatched_fields=tuple(fields),
    )
