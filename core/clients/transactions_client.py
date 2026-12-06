from core.helpers.logger import log, log_sensitive
from core.helpers.redact import mask_account
from core.models.creation_result import (
    CREATED,
    DUPLICATE,
    INVALID,
    LEGACY_OPPOSITE_SIGN_MESSAGE,
    REVIEW_NEEDED,
    CreationResult,
)
from core.models.transaction import Transaction
from core.money import (
    EXPENSE,
    INCOME,
    AmountError,
    amounts_match,
    parse_localized_amount,
    sure_entry_amount_from_payload,
    to_api_string,
    to_sure_entry_amount,
    validate_sure_amount,
)


class TransactionsClient:
    def __init__(self, base_client):
        self.base = base_client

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
