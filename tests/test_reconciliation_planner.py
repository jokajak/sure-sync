from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from core.services.reconciliation import (
    Canonical,
    CompleteCoverage,
    Fingerprint,
    Observation,
    Outcome,
    Reason,
    plan_reconciliation,
)

DAY = date(2026, 1, 5)
KEY = Fingerprint("checking", "USD", DAY, Decimal("-5.00"), "demo cafe")
COVERAGE = [CompleteCoverage("checking", "USD", DAY, DAY)]


def test_complete_import_preserves_two_then_zero_then_one():
    history = []
    counts = []
    for size in (2, 2, 3):
        rows = [Observation(str(i), KEY) for i in range(size)]
        plan = plan_reconciliation(reversed(rows), history, COVERAGE)
        assert [decision.row_id for decision in plan.decisions] == [
            row.row_id for row in reversed(rows)
        ]
        new = [
            decision for decision in plan.decisions if decision.outcome == Outcome.NEW
        ]
        counts.append(len(new))
        matches = [
            decision.canonical_ids[0]
            for decision in plan.decisions
            if decision.outcome == Outcome.MATCH
        ]
        assert len(matches) == len(set(matches))
        assert not plan.unconfirmed_canonical_ids
        for _decision in new:
            history.append(Canonical(f"canonical-{len(history)}", KEY))

    assert counts == [2, 0, 1]
    assert len(history) == 3


def test_stable_ref_matches_first_and_distinct_ref_never_content_matches():
    history = [Canonical("previous", KEY, "purchase-1")]
    rows = [
        Observation("content", KEY),
        Observation("stable", KEY, "purchase-1"),
        Observation("distinct", KEY, "purchase-2"),
    ]
    decisions = plan_reconciliation(rows, history, COVERAGE).decisions
    assert [row.outcome for row in decisions] == [
        Outcome.NEW,
        Outcome.MATCH,
        Outcome.NEW,
    ]
    assert decisions[1].canonical_ids == ("previous",)


def test_same_ref_is_scoped_by_account():
    other = replace(KEY, account="savings")
    decisions = plan_reconciliation(
        [Observation("other", other, "same"), Observation("known", KEY, "same")],
        [Canonical("previous", KEY, "same")],
    ).decisions
    assert [row.outcome for row in decisions] == [Outcome.NEW, Outcome.MATCH]


def test_same_ref_in_other_currency_is_new_without_declared_coverage():
    euro = replace(KEY, currency="EUR")
    (decision,) = plan_reconciliation(
        [Observation("usd", KEY, "same")],
        [Canonical("previous-eur", euro, "same")],
    ).decisions
    assert decision.outcome == Outcome.NEW
    assert decision.canonical_ids == ()


def test_same_ref_in_two_currencies_matches_only_within_each_currency():
    euro = replace(KEY, currency="EUR")
    decisions = plan_reconciliation(
        [Observation("usd", KEY, "same"), Observation("eur", euro, "same")],
        [
            Canonical("previous-eur", euro, "same"),
            Canonical("previous-usd", KEY, "same"),
        ],
    ).decisions
    assert [(row.outcome, row.canonical_ids) for row in decisions] == [
        (Outcome.MATCH, ("previous-usd",)),
        (Outcome.MATCH, ("previous-eur",)),
    ]


@pytest.mark.parametrize("duplicate_in_history", [False, True])
def test_repeated_stable_id_goes_to_review(duplicate_in_history):
    history = [Canonical("first", KEY, "bank-id")]
    rows = [Observation("first", KEY, "bank-id")]
    if duplicate_in_history:
        history.append(Canonical("second", KEY, "bank-id"))
    else:
        rows.append(Observation("second", KEY, "bank-id"))
    rows.append(Observation("no-id", KEY))

    plan = plan_reconciliation(rows, history, COVERAGE)
    assert all(item.outcome == Outcome.REVIEW for item in plan.decisions)
    assert plan.decisions[0].reason == Reason.REPEATED_REF
    assert plan.decisions[-1].reason == Reason.CONFLICTING_REF


def test_a_changed_amount_under_same_id_is_not_silently_merged():
    new_key = replace(KEY, amount=Decimal("-6.00"))
    plan = plan_reconciliation(
        [Observation("now", new_key, "bank-id"), Observation("no-id", KEY)],
        [Canonical("before", KEY, "bank-id")],
        COVERAGE,
    )
    assert [item.reason for item in plan.decisions] == [
        Reason.CONFLICTING_REF,
        Reason.CONFLICTING_REF,
    ]
    assert plan.unconfirmed_canonical_ids == ("before",)


def test_cross_format_needs_coverage_for_content_match():
    history = [Canonical("before", KEY, "ofx-id")]
    rows = [Observation("csv", KEY)]
    unknown = plan_reconciliation(rows, history)
    assert unknown.decisions[0].outcome == Outcome.REVIEW
    assert unknown.decisions[0].reason == Reason.UNCERTAIN_COVERAGE

    complete = plan_reconciliation(rows, history, COVERAGE)
    assert complete.decisions[0].outcome == Outcome.MATCH
    assert complete.decisions[0].canonical_ids == ("before",)

    reverse = plan_reconciliation(
        [Observation("ofx", KEY, "ofx-id")], [Canonical("csv", KEY)], COVERAGE
    )
    assert reverse.decisions[0].outcome == Outcome.MATCH
    assert reverse.decisions[0].canonical_ids == ("csv",)


def test_new_stable_refs_competing_for_old_csv_row_require_review():
    plan = plan_reconciliation(
        [Observation("one", KEY, "bank-id-1"), Observation("two", KEY, "bank-id-2")],
        [Canonical("old-csv", KEY)],
        COVERAGE,
    )
    assert all(decision.reason == Reason.MIXED_REFS for decision in plan.decisions)
    assert plan.unconfirmed_canonical_ids == ("old-csv",)


def test_shortfall_and_date_drift_preserve_candidates():
    history = [Canonical("a", KEY), Canonical("b", KEY)]
    shortfall = plan_reconciliation([Observation("only", KEY)], history, COVERAGE)
    assert shortfall.decisions[0].reason == Reason.COVERAGE_SHORTFALL
    assert shortfall.decisions[0].canonical_ids == ("a", "b")
    assert shortfall.unconfirmed_canonical_ids == ("a", "b")

    shifted = replace(KEY, posted_on=date(2026, 1, 6))
    drift = plan_reconciliation([Observation("later", shifted)], history)
    assert drift.decisions[0].reason == Reason.NEAR_DATE
    assert drift.decisions[0].canonical_ids == ("a", "b")


def test_fingerprints_keep_account_currency_and_precise_amount_separate():
    keys = [
        replace(KEY, currency="EUR"),
        replace(KEY, account="savings"),
        replace(KEY, amount=Decimal("-5.0000000000000000001")),
    ]
    plan = plan_reconciliation(
        [Observation(str(i), key) for i, key in enumerate(keys)],
        [Canonical("old", KEY)],
        COVERAGE,
    )
    assert all(row.outcome == Outcome.NEW for row in plan.decisions)
    assert plan.unconfirmed_canonical_ids == ("old",)


def test_partial_overlap_does_not_count_uncovered_days_as_complete():
    earlier = replace(KEY, posted_on=date(2026, 1, 1))
    plan = plan_reconciliation(
        [Observation("overlap", KEY), Observation("filtered", earlier)],
        [Canonical("overlap", KEY), Canonical("other", earlier)],
        COVERAGE,
    )
    assert [row.outcome for row in plan.decisions] == [Outcome.MATCH, Outcome.REVIEW]
    assert not plan.unconfirmed_canonical_ids


@pytest.mark.parametrize("amount", [1.0, Decimal("NaN"), Decimal("Infinity")])
def test_invalid_fingerprint_amount_is_rejected(amount):
    with pytest.raises(ValueError, match="finite Decimal"):
        replace(KEY, amount=amount)


def test_repeated_new_id_reserves_historical_exact_candidate_for_review():
    plan = plan_reconciliation(
        [
            Observation("once", KEY, "repeated"),
            Observation("twice", KEY, "repeated"),
            Observation("no-id", KEY),
        ],
        [Canonical("old-csv", KEY)],
        COVERAGE,
    )
    assert [row.outcome for row in plan.decisions] == [Outcome.REVIEW] * 3
    assert all(row.canonical_ids == ("old-csv",) for row in plan.decisions)


@pytest.mark.parametrize("reverse", [False, True])
def test_exact_matches_before_near_date_makes_group_order_irrelevant(reverse):
    shifted_key = replace(KEY, posted_on=date(2026, 1, 6))
    rows = [Observation("shifted", shifted_key), Observation("exact", KEY)]
    if reverse:
        rows.reverse()
    plan = plan_reconciliation(rows, [Canonical("prior", KEY)], COVERAGE)
    assert {row.row_id: row.outcome for row in plan.decisions} == {
        "shifted": Outcome.NEW,
        "exact": Outcome.MATCH,
    }


def test_surplus_still_checks_for_unconfirmed_neighbor():
    shifted = replace(KEY, posted_on=date(2026, 1, 6))
    plan = plan_reconciliation(
        [Observation("a", KEY), Observation("b", KEY)],
        [Canonical("old-exact", KEY), Canonical("old-near", shifted)],
        COVERAGE,
    )
    assert [row.reason for row in plan.decisions] == [
        Reason.OCCURRENCE,
        Reason.NEAR_DATE,
    ]
    assert plan.decisions[1].canonical_ids == ("old-near",)


def test_cross_format_binding_requires_consistent_residual_count():
    history = [Canonical("stable-history", KEY, "A"), Canonical("csv-history", KEY)]
    new_ref = Observation("new-ref", KEY, "C")

    incomplete = plan_reconciliation([new_ref], history, COVERAGE)
    decision = incomplete.decisions[0]
    assert decision.outcome == Outcome.REVIEW
    assert decision.reason == Reason.COVERAGE_SHORTFALL
    assert decision.canonical_ids == ("csv-history", "stable-history")
    assert incomplete.unconfirmed_canonical_ids == ("csv-history", "stable-history")

    complete = plan_reconciliation(
        [new_ref, Observation("exact-ref", KEY, "A")], history, COVERAGE
    )
    assert [decision.canonical_ids for decision in complete.decisions] == [
        ("csv-history",),
        ("stable-history",),
    ]
    assert all(decision.outcome == Outcome.MATCH for decision in complete.decisions)
    assert not complete.unconfirmed_canonical_ids


@pytest.mark.parametrize("coverage", [[], COVERAGE])
def test_reissued_stable_ref_goes_to_review(coverage):
    old = Canonical("previous", KEY, "old-id")
    rows = [Observation("input", KEY, "replacement-id")]
    plan = plan_reconciliation(rows, [old], coverage)

    assert plan.decisions[0].outcome == Outcome.REVIEW
    assert plan.decisions[0].reason == Reason.POSSIBLE_REISSUED_REF
    assert plan.decisions[0].canonical_ids == ("previous",)


def test_new_ref_and_ref_less_row_do_not_compete_for_unmatched_known_ref():
    history = [Canonical("previous", KEY, "old-id")]
    rows = [Observation("new-id", KEY, "another-id"), Observation("no-id", KEY)]
    for order in (rows, list(reversed(rows))):
        plan = plan_reconciliation(order, history, COVERAGE)
        assert all(item.outcome == Outcome.REVIEW for item in plan.decisions)
        assert all(item.canonical_ids == ("previous",) for item in plan.decisions)
        assert plan.unconfirmed_canonical_ids == ("previous",)
