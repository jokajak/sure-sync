import threading
import time
from email.utils import parsedate_to_datetime

import requests

from core.helpers.errors import (
    DELIVERY_AMBIGUOUS,
    DELIVERY_CREATED,
    DELIVERY_EXISTING,
    INVALID_TRANSACTION,
    SURE_API_ERROR,
    SURE_IDEMPOTENCY_NOT_CONFIRMED,
    SURE_IDEMPOTENCY_UNSUPPORTED,
    delivery_failed,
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
    REVIEW_NEEDED,
    CreationResult,
)
from core.models.delivery_result import DeliveryResult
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

# Retry reasons (fixed words, safe for the default log).
RETRY_TIMEOUT = "timeout"
RETRY_CONNECTION = "connection"
RETRY_SERVER_ERROR = "server_error"
RETRY_RATE_LIMITED = "rate_limited"
RETRY_BAD_RESPONSE = "bad_response"

DEFAULT_MAX_RETRY_AFTER = 60.0


def _parse_retry_after(value, now: float):
    """Seconds to wait from a ``Retry-After`` header, or None if unusable."""
    if value is None:
        return None
    text = str(value).strip()
    if text.isdigit():
        return float(text)
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None or when.tzinfo is None:
        return None
    return max(0.0, when.timestamp() - now)


class TransactionsClient:
    def __init__(self, base_client, sleep=None, clock=None):
        self.base = base_client
        # Injectable for tests: sleep(seconds) and clock() -> epoch seconds.
        self._sleep = sleep or time.sleep
        self._clock = clock or time.time
        # Cached idempotency verdict (None = not yet established).
        self._idempotency_supported = None
        self._probe_lock = threading.Lock()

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
        """Whether this Sure server honours ``source``/``external_id`` on create.

        Fails closed: anything other than positive evidence returns False.
        A definite verdict (a transaction was inspected) is cached for the
        lifetime of this client; errors and an empty list are not cached, so
        a later call probes again.
        """
        with self._probe_lock:
            if self._idempotency_supported is not None and not refresh:
                return self._idempotency_supported
            supported, reason, definite = self._probe_idempotency()
            if definite:
                self._idempotency_supported = supported
            verdict = "supported" if supported else "unsupported"
            log(f"txn.probe idempotency={verdict} reason={reason}")
            return supported

    def _probe_idempotency(self):
        """Return ``(supported, reason, definite)``; ``reason`` is a fixed word."""
        try:
            response = self.list(params={"per_page": 1})
        except requests.RequestException as e:
            log_sensitive(f"Idempotency probe request failed: {e}")
            return False, "error", False
        if not isinstance(response, dict):
            return False, "malformed", False
        transactions = response.get("transactions")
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

        Returns ``(result, retry_reason, retry_after)``: ``retry_reason`` is
        None when retrying cannot change the outcome, and ``retry_after`` is
        the server-requested wait in seconds (or None).
        """
        body = transaction.to_json()
        body["external_id"] = external_id
        body["source"] = SURE_SOURCE
        self._log_sensitive_delivery(transaction, external_id)

        try:
            response = self.base.post_response(
                "/transactions", json={"transaction": body}
            )
        except requests.Timeout as e:
            log_sensitive(f"Idempotent create timed out: {e}")
            return _ambiguous(f"{SURE_API_ERROR}:timeout"), RETRY_TIMEOUT, None
        except requests.ConnectionError as e:
            log_sensitive(f"Idempotent create connection error: {e}")
            return _ambiguous(f"{SURE_API_ERROR}:connection"), RETRY_CONNECTION, None
        except requests.RequestException as e:
            # Malformed URL, redirect loop, ...: not a transient condition.
            log_sensitive(f"Idempotent create request error: {e}")
            return _ambiguous(SURE_API_ERROR), None, None

        status = response.status_code
        code = f"{SURE_API_ERROR}:{status}"
        retry_after = None
        if status in (429, 503):
            retry_after = _parse_retry_after(
                response.headers.get("Retry-After"), self._clock()
            )
        if status == 429:
            # Rejected before the request was processed: nothing was written.
            return _failed(code), RETRY_RATE_LIMITED, retry_after
        if 500 <= status <= 599:
            # Sure's create rescues every error as a 500, including errors
            # raised after the entry was saved: the write may have happened.
            log_sensitive(f"Idempotent create server error {status}: {response.text}")
            return _ambiguous(code), RETRY_SERVER_ERROR, retry_after
        if status not in (200, 201):
            if 200 <= status <= 299:
                return _ambiguous(code), RETRY_BAD_RESPONSE, None
            # 4xx validation / authorization / not found: deterministic.
            log_sensitive(f"Idempotent create rejected {status}: {response.text}")
            return _failed(code), None, None

        try:
            payload = response.json()
        except ValueError:
            payload = None
        # show.json.jbuilder renders the transaction at the top level.
        remote_id = payload.get("id") if isinstance(payload, dict) else None
        if not isinstance(remote_id, str) or not remote_id:
            log_sensitive(f"Idempotent create: unreadable {status} response")
            return _ambiguous(SURE_API_ERROR), RETRY_BAD_RESPONSE, None

        if (
            payload.get("external_id") != external_id
            or payload.get("source") != SURE_SOURCE
        ):
            # The server ignored the idempotency params (older Sure drops
            # unpermitted params), so it may have created an entry that is
            # not deduplicated. Never retry, and stop trusting the probe.
            self._idempotency_supported = False
            log_sensitive(
                f"Idempotent create echo mismatch | Remote ID: {remote_id} | "
                f"Sent external_id: {external_id} | "
                f"Got external_id: {payload.get('external_id')} | "
                f"Got source: {payload.get('source')}"
            )
            result = _failed(
                SURE_IDEMPOTENCY_UNSUPPORTED,
                message="Sure did not honour the idempotency key",
            )
            result.remote_id = remote_id
            return result, None, None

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
        return result, None, None

    def _preflight(self, transaction: Transaction, external_id):
        """A FAILED CreationResult if nothing may be sent, else None."""
        reason = self._invalid_reason(transaction, external_id)
        if reason is not None:
            log(f"txn.deliver invalid reason={reason}")
            return _failed(INVALID_TRANSACTION, message="Invalid transaction")
        if not self.supports_idempotency():
            log(f"txn.deliver refused code={SURE_IDEMPOTENCY_NOT_CONFIRMED}")
            return _failed(
                SURE_IDEMPOTENCY_NOT_CONFIRMED,
                message="Sure idempotency support not confirmed",
            )
        return None

    def create_idempotent(
        self, transaction: Transaction, external_id: str
    ) -> CreationResult:
        """Create ``transaction`` once per (account, SURE_SOURCE, external_id).

        One request, no retry. ``status`` is CREATED (HTTP 201), EXISTING
        (HTTP 200: Sure already had it), AMBIGUOUS (may or may not have been
        applied) or FAILED; ``code`` holds a safe error code for the last two
        and ``remote_id`` Sure's transaction id when one was returned.
        Refuses to send anything unless ``supports_idempotency()`` is True.
        """
        refused = self._preflight(transaction, external_id)
        if refused is not None:
            return refused
        result, _reason, _retry_after = self._attempt(transaction, external_id)
        _log_outcome(result, attempt=1)
        return result

    def deliver_with_retry(
        self,
        transaction: Transaction,
        external_id: str,
        attempts: int = 3,
        backoff=1.0,
        max_retry_after: float = DEFAULT_MAX_RETRY_AFTER,
        sleep=None,
    ) -> DeliveryResult:
        """Deliver with retries, safe because the idempotency key never changes.

        Retries only ambiguous or transient outcomes (timeout, connection
        error, 5xx, 429), always with the same ``external_id``, and only on a
        server whose idempotency support was confirmed. 4xx responses and an
        idempotency echo mismatch are never retried.

        ``backoff`` is the base delay in seconds (doubled per retry) or a
        callable ``attempt -> seconds``. A 429/503 ``Retry-After`` is honoured
        when it is at most ``max_retry_after`` seconds; a longer one ends the
        delivery instead of sleeping. ``sleep`` overrides the client's for
        this call (the clock used for HTTP-date ``Retry-After`` is the
        client's).
        """
        if attempts < 1:
            raise ValueError("attempts must be at least 1")
        sleep = sleep or self._sleep

        refused = self._preflight(transaction, external_id)
        if refused is not None:
            return DeliveryResult(state=delivery_failed(refused.code), attempts=0)

        saw_ambiguous = False
        sent = 0
        while True:
            sent += 1
            result, retry_reason, retry_after = self._attempt(transaction, external_id)
            if result.status in (CREATED, EXISTING):
                _log_outcome(result, sent)
                state = (
                    DELIVERY_CREATED if result.status == CREATED else DELIVERY_EXISTING
                )
                return DeliveryResult(
                    state=state, remote_id=result.remote_id, attempts=sent
                )
            saw_ambiguous = saw_ambiguous or result.status == AMBIGUOUS
            if retry_reason is None or sent >= attempts:
                break
            if callable(backoff):
                delay = backoff(sent)
            else:
                delay = backoff * 2 ** (sent - 1)
            if retry_after is not None:
                if retry_after > max_retry_after:
                    log(f"txn.deliver giveup attempt={sent} reason=retry_after_cap")
                    break
                delay = max(delay, retry_after)
            log(f"txn.deliver retry attempt={sent + 1} reason={retry_reason}")
            sleep(delay)

        # A 429 proves nothing about an earlier timed-out attempt, so that
        # stays ambiguous. A 4xx does: Sure looks the external_id up before it
        # validates, so a committed earlier attempt would have produced a 200.
        if result.status == AMBIGUOUS or (
            retry_reason == RETRY_RATE_LIMITED and saw_ambiguous
        ):
            log(f"txn.deliver {DELIVERY_AMBIGUOUS} attempts={sent}")
            return DeliveryResult(
                state=DELIVERY_AMBIGUOUS, remote_id=result.remote_id, attempts=sent
            )
        log(f"txn.deliver failed code={result.code} attempts={sent}")
        return DeliveryResult(
            state=delivery_failed(result.code),
            remote_id=result.remote_id,
            attempts=sent,
        )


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
