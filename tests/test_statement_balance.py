import unittest
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal, Inexact, localcontext

from core.statement_balance import (
    BalancePoint,
    BalanceReason,
    BalanceScope,
    BalanceStatus,
    BalanceWindow,
    PostedAmount,
    check_statement_balance,
)


class StatementBalanceTests(unittest.TestCase):
    scope = BalanceScope("synthetic-checking", "USD")
    opening_date = date(2026, 11, 30)
    posting_date = date(2026, 12, 5)
    closing_date = date(2026, 12, 31)
    window = BalanceWindow(opening_date, closing_date, True)

    def check(
        self, opening="100.00", closing="98.75", postings=("-2.50", "1.25"), **kwargs
    ):
        scope = kwargs.pop("scope", self.scope)
        return check_statement_balance(
            scope,
            opening=kwargs.pop(
                "opening_point",
                BalancePoint(scope, self.opening_date, Decimal(opening)),
            ),
            closing=kwargs.pop(
                "closing_point",
                BalancePoint(scope, self.closing_date, Decimal(closing)),
            ),
            window=kwargs.pop("window", self.window),
            postings=(
                posting
                if isinstance(posting, PostedAmount)
                else PostedAmount(scope, self.posting_date, Decimal(posting))
                for posting in postings
            ),
            **kwargs,
        )

    def test_depository_and_credit_card_ledgers(self):
        cases = [
            ("100.00", "98.75", ("-2.50", "1.25")),
            ("-100.00", "-117.09", ("-22.09", "5.00")),
            ("0.0", "0.0", ()),
            ("-1", "-11.00", ("-5.00", "-5.00")),
        ]
        for opening, closing, postings in cases:
            with self.subTest(opening=opening, closing=closing):
                result = self.check(opening, closing, postings)
                self.assertEqual(result.status, BalanceStatus.VERIFIED)
                self.assertEqual(result.reason, BalanceReason.MATCHED)
                self.assertEqual(result.transaction_count, len(postings))
                self.assertFalse(result.requires_review)

    def test_incorrect_sign_produces_reviewable_mismatch(self):
        result = self.check(postings=("2.50", "1.25"))
        self.assertEqual(result.status, BalanceStatus.FAILED)
        self.assertEqual(result.reason, BalanceReason.MISMATCH)
        self.assertEqual(result.expected_closing, Decimal("103.75"))
        self.assertEqual(result.actual_closing, Decimal("98.75"))
        self.assertTrue(result.requires_review)

    def test_missing_or_unverifiable_evidence_is_unavailable(self):
        cases = [
            ({"opening_point": None}, BalanceReason.MISSING_BALANCE),
            ({"closing_point": None}, BalanceReason.MISSING_BALANCE),
            ({"window": None}, BalanceReason.UNCONFIRMED_COVERAGE),
            (
                {"window": replace(self.window, complete=False)},
                BalanceReason.UNCONFIRMED_COVERAGE,
            ),
            (
                {
                    "closing_point": BalancePoint(
                        self.scope, date(2027, 1, 1), Decimal("98.75")
                    )
                },
                BalanceReason.BALANCE_DATE_MISMATCH,
            ),
        ]
        for kwargs, reason in cases:
            with self.subTest(reason=reason):
                result = self.check(**kwargs)
                self.assertEqual(result.status, BalanceStatus.UNAVAILABLE)
                self.assertEqual(result.reason, reason)
                self.assertFalse(result.requires_review)

    def test_mixed_accounts_and_currencies_fail_without_summing(self):
        for scope in (
            BalanceScope("synthetic-savings", "USD"),
            BalanceScope(self.scope.account_id, "EUR"),
        ):
            with self.subTest(scope=scope):
                result = self.check(
                    postings=(PostedAmount(scope, self.posting_date, Decimal("1.25")),)
                )
                self.assertEqual(result.status, BalanceStatus.FAILED)
                self.assertEqual(result.reason, BalanceReason.SCOPE_MISMATCH)
                self.assertIsNone(result.expected_closing)
                self.assertEqual(
                    self.check(
                        opening_point=BalancePoint(
                            scope, self.opening_date, Decimal(100)
                        )
                    ).reason,
                    BalanceReason.SCOPE_MISMATCH,
                )

    def test_checks_window_boundaries(self):
        for day in (self.opening_date, date(2027, 1, 1)):
            with self.subTest(day=day):
                result = self.check(
                    postings=(PostedAmount(self.scope, day, Decimal("1.25")),)
                )
                self.assertEqual(result.reason, BalanceReason.OUT_OF_WINDOW)
        result = self.check(
            closing="101.25",
            postings=(PostedAmount(self.scope, self.closing_date, Decimal("1.25")),),
        )
        self.assertEqual(result.status, BalanceStatus.VERIFIED)
        reversed_window = BalanceWindow(self.closing_date, self.opening_date, True)
        self.assertEqual(
            self.check(window=reversed_window).reason, BalanceReason.INVALID_WINDOW
        )

    def test_rejects_timestamps_as_invalid_not_out_of_window(self):
        timestamp = datetime(2026, 12, 5, 12, tzinfo=UTC)
        bad_amount = PostedAmount(self.scope, timestamp, Decimal("-2.50"))
        bad_point = BalancePoint(self.scope, timestamp, Decimal("98.75"))
        bad_window = replace(self.window, closing_as_of=timestamp)
        for kwargs in (
            {"postings": (bad_amount,)},
            {"closing_point": bad_point},
            {"window": bad_window},
        ):
            with self.subTest(kwargs=kwargs):
                result = self.check(**kwargs)
                self.assertIs(result.status, BalanceStatus.FAILED)
                self.assertIs(result.reason, BalanceReason.INVALID_INPUT)

    def test_arithmetic_does_not_inherit_ambient_decimal_context(self):
        large = "98765432101234567890123456789.99"
        with localcontext() as ctx:
            ctx.prec = 3
            ctx.Emax = 8
            ctx.traps[Inexact] = True
            result = self.check(
                opening=large,
                closing="98765432101234567890123466790.0000",
                postings=("0.0100",) + ("0.10",) * 100_000,
            )
            cancellation = self.check(
                opening="1E+50",
                closing="0.000000000001",
                postings=("0.000000000001", "-1E+50"),
            )
        self.assertEqual(result.status, BalanceStatus.VERIFIED)
        self.assertEqual(
            str(result.expected_closing), "98765432101234567890123466790.0000"
        )
        self.assertEqual(cancellation.status, BalanceStatus.VERIFIED)

    def test_invalid_amounts_and_scope_are_rejected(self):
        for value in (Decimal("NaN"), Decimal("Infinity"), Decimal("1E+1001"), 1.25):
            with self.subTest(value=value):
                result = self.check(
                    postings=(PostedAmount(self.scope, self.posting_date, value),)
                )
                self.assertEqual(result.status, BalanceStatus.FAILED)
                self.assertEqual(result.reason, BalanceReason.INVALID_AMOUNT)
        self.assertEqual(
            self.check(scope=BalanceScope("synthetic-checking", "usd")).reason,
            BalanceReason.INVALID_SCOPE,
        )


if __name__ == "__main__":
    unittest.main()
