"""Adapt one parsed OFX/QFX statement to the pure ledger balance checker."""

from collections.abc import Iterable, Mapping
from datetime import date
from decimal import Decimal

from core.statement_balance import (
    BalancePoint,
    BalanceReason,
    BalanceResult,
    BalanceScope,
    BalanceStatus,
    BalanceWindow,
    PostedAmount,
    check_statement_balance,
)

_STATEMENT_FIELDS = (
    "statement_number",
    "bank_id",
    "institution_org",
    "institution_fid",
    "intu_bid",
    "account_id",
    "currency",
    "ledger_balance_on",
)


def check_parsed_statement_balance(
    scope: BalanceScope,
    *,
    rows: Iterable[Mapping],
    opening: BalancePoint | None,
    window: BalanceWindow | None,
) -> BalanceResult:
    """Check rows from one statement in one parse result.

    The caller must establish the institution/account match and provide an
    opening balance and independently supported whole-day coverage. The
    scope uses the statement account ID and currency. Parsed calendar dates
    are not evidence of completeness. No persistence or delivery is done.
    """

    def reject(reason: BalanceReason) -> BalanceResult:
        return BalanceResult(BalanceStatus.FAILED, reason, scope, window)

    postings = []
    closing = None
    statement = None
    for row in rows:
        source = row.get("source") if isinstance(row, Mapping) else None
        if not isinstance(source, Mapping):
            return reject(BalanceReason.INVALID_INPUT)
        if (source.get("account_id"), source.get("currency")) != (
            scope.account_id,
            scope.currency,
        ):
            return reject(BalanceReason.SCOPE_MISMATCH)

        posted_on = source.get("posted_on")
        closing_on = source.get("ledger_balance_on")
        if type(posted_on) is not date or (
            closing_on is not None and type(closing_on) is not date
        ):
            return reject(BalanceReason.INVALID_INPUT)

        closing_amount = source.get("ledger_balance")
        # Compare Decimal representations without evaluating NaN equality;
        # the checker, not Python's ambient Decimal context, validates amounts.
        balance_key = (
            closing_amount.as_tuple()
            if isinstance(closing_amount, Decimal)
            else closing_amount
        )
        current = (*[source.get(field) for field in _STATEMENT_FIELDS], balance_key)
        if statement is None:
            statement = current
            if closing_on is not None and closing_amount is not None:
                closing = BalancePoint(scope, closing_on, closing_amount)
        elif current != statement:
            return reject(BalanceReason.INVALID_INPUT)

        # Keep the signed source amount and retain each occurrence. Sure's
        # delivery amount/sign convention is not a ledger balance input.
        postings.append(PostedAmount(scope, posted_on, row.get("amount")))

    return check_statement_balance(
        scope, window=window, opening=opening, closing=closing, postings=postings
    )
