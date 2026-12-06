"""Check a single statement's closing balance without persistence or network I/O."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Context, Decimal, localcontext
from enum import StrEnum

# Bound the precision of untrusted Decimals before allocating arithmetic buffers.
# This is far wider than financial values but also rejects pathological exponents.
_AMOUNT_DIGITS = 1_000


class BalanceStatus(StrEnum):
    VERIFIED = "verified"
    FAILED = "failed"
    UNAVAILABLE = "unavailable"


class BalanceReason(StrEnum):
    MATCHED = "matched"
    MISMATCH = "mismatch"
    MISSING_BALANCE = "missing_balance"
    UNCONFIRMED_COVERAGE = "unconfirmed_coverage"
    BALANCE_DATE_MISMATCH = "balance_date_mismatch"
    INVALID_WINDOW = "invalid_window"
    INVALID_SCOPE = "invalid_scope"
    SCOPE_MISMATCH = "scope_mismatch"
    OUT_OF_WINDOW = "out_of_window"
    INVALID_INPUT = "invalid_input"
    INVALID_AMOUNT = "invalid_amount"


@dataclass(frozen=True)
class BalanceScope:
    account_id: str
    currency: str


@dataclass(frozen=True)
class BalancePoint:
    scope: BalanceScope
    as_of: date
    amount: Decimal


@dataclass(frozen=True)
class PostedAmount:
    scope: BalanceScope
    posted_on: date
    amount: Decimal


@dataclass(frozen=True)
class BalanceWindow:
    """Whole-day window (opening_as_of, closing_as_of].

    Only a caller with affirmative coverage evidence should set complete.
    Earliest/latest observed posting dates are not proof of completeness.
    """

    opening_as_of: date
    closing_as_of: date
    complete: bool = False


@dataclass(frozen=True)
class BalanceResult:
    status: BalanceStatus
    reason: BalanceReason
    scope: BalanceScope
    window: BalanceWindow | None
    expected_closing: Decimal | None = None
    actual_closing: Decimal | None = None
    transaction_count: int | None = None

    @property
    def requires_review(self) -> bool:
        return self.status is BalanceStatus.FAILED


def _valid_amount(value: Decimal) -> bool:
    if not isinstance(value, Decimal) or not value.is_finite():
        return False
    _, digits, exponent = value.as_tuple()
    return (
        len(digits) <= _AMOUNT_DIGITS
        and isinstance(exponent, int)
        and abs(exponent) <= _AMOUNT_DIGITS
    )


def _exact_sum(values: list[Decimal]) -> Decimal:
    # Every input can be represented at the smallest exponent. Allocate enough
    # coefficient digits for the largest aligned input plus all possible carries.
    lowest_exponent = min(value.as_tuple().exponent for value in values)
    # Only finite Decimals are passed in, so their exponents are integers.
    precision = max(value.adjusted() - lowest_exponent + 1 for value in values)
    precision += len(str(len(values)))
    with localcontext(Context(prec=precision)):
        # Starting from the first input preserves its original exponent when the
        # export has no rows, including a balance with a positive exponent.
        return sum(values[1:], values[0])


def check_statement_balance(
    scope: BalanceScope,
    *,
    window: BalanceWindow | None,
    opening: BalancePoint | None,
    closing: BalancePoint | None,
    postings: Iterable[PostedAmount],
) -> BalanceResult:
    """Check opening plus all signed postings against closing in one ledger scope.

    The caller supplies balance points and proven statement coverage; the checker
    never infers either from transaction dates or synthesizes a missing balance.
    Use the ledger's own sign convention for both balances and postings.
    """

    def result(
        status: BalanceStatus,
        reason: BalanceReason,
        **details: Decimal | int,
    ) -> BalanceResult:
        return BalanceResult(status, reason, scope, window, **details)

    if (
        not isinstance(scope.account_id, str)
        or not scope.account_id.strip()
        or not isinstance(scope.currency, str)
        or not re.fullmatch(r"[A-Z]{3}", scope.currency)
    ):
        return result(BalanceStatus.FAILED, BalanceReason.INVALID_SCOPE)
    for point in (opening, closing):
        if point is None:
            continue
        if point.scope != scope:
            return result(BalanceStatus.FAILED, BalanceReason.SCOPE_MISMATCH)
        if type(point.as_of) is not date:
            return result(BalanceStatus.FAILED, BalanceReason.INVALID_INPUT)
        if not _valid_amount(point.amount):
            return result(BalanceStatus.FAILED, BalanceReason.INVALID_AMOUNT)
    if opening is None or closing is None:
        return result(BalanceStatus.UNAVAILABLE, BalanceReason.MISSING_BALANCE)
    if window is None or window.complete is not True:
        return result(BalanceStatus.UNAVAILABLE, BalanceReason.UNCONFIRMED_COVERAGE)
    if type(window.opening_as_of) is not date or type(window.closing_as_of) is not date:
        return result(BalanceStatus.FAILED, BalanceReason.INVALID_INPUT)
    if window.opening_as_of >= window.closing_as_of:
        return result(BalanceStatus.FAILED, BalanceReason.INVALID_WINDOW)
    if opening.as_of != window.opening_as_of or closing.as_of != window.closing_as_of:
        return result(BalanceStatus.UNAVAILABLE, BalanceReason.BALANCE_DATE_MISMATCH)

    values = [opening.amount]
    for posting in postings:
        if posting.scope != scope:
            return result(BalanceStatus.FAILED, BalanceReason.SCOPE_MISMATCH)
        if type(posting.posted_on) is not date:
            return result(BalanceStatus.FAILED, BalanceReason.INVALID_INPUT)
        if not window.opening_as_of < posting.posted_on <= window.closing_as_of:
            return result(BalanceStatus.FAILED, BalanceReason.OUT_OF_WINDOW)
        if not _valid_amount(posting.amount):
            return result(BalanceStatus.FAILED, BalanceReason.INVALID_AMOUNT)
        values.append(posting.amount)

    expected = _exact_sum(values)
    matched = expected == closing.amount
    return result(
        BalanceStatus.VERIFIED if matched else BalanceStatus.FAILED,
        BalanceReason.MATCHED if matched else BalanceReason.MISMATCH,
        expected_closing=expected,
        actual_closing=closing.amount,
        transaction_count=len(values) - 1,
    )
