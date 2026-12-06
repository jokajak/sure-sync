from dataclasses import replace

import pytest

from core.services.account_resolver import (
    AccountBinding,
    AccountResolution,
    SourceAccount,
    resolve_account,
)
from core.services.account_resolver import (
    AccountResolutionReason as Reason,
)


@pytest.mark.parametrize("account_id", ["0012", "aBc:0012", " value ", "0"])
def test_opaque_account_and_routing_ids_are_compared_exactly(account_id):
    source = SourceAccount(
        account_id, "0001", account_kind="bank", account_type="CHECKING"
    )
    bindings = [
        AccountBinding(SourceAccount(account_id, "1"), "other"),
        AccountBinding(source, "target"),
    ]
    assert resolve_account(source, bindings) == AccountResolution(
        Reason.MATCHED, "target"
    )


@pytest.mark.parametrize("different", ["12", "0012 ", " 0012", "OO12"])
def test_partial_or_changed_account_id_is_not_used(different):
    mapping = AccountBinding(SourceAccount("0012", "0001"), "target")
    assert resolve_account(SourceAccount(different, "0001"), [mapping]) == (
        AccountResolution(Reason.NO_MAPPING)
    )


@pytest.mark.parametrize("bank_id", [None, "", " \t"])
def test_card_without_routing_uses_full_fi_pair_never_account_id_alone(bank_id):
    source = SourceAccount("0012", bank_id, "ORG-A", "FID", account_kind="credit_card")
    bindings = [
        AccountBinding(SourceAccount("0012", None, "ORG-B", "FID"), "foreign"),
        AccountBinding(SourceAccount("0012", ""), "legacy-unscoped"),
        AccountBinding(replace(source, bank_id=None), "target"),
    ]
    assert resolve_account(source, bindings) == AccountResolution(
        Reason.MATCHED, "target"
    )
    assert resolve_account(source, bindings[:2]) == AccountResolution(Reason.NO_MAPPING)


@pytest.mark.parametrize(
    "source, reason",
    [
        (SourceAccount(), Reason.MISSING_ACCOUNT_ID),
        (SourceAccount(" "), Reason.MISSING_ACCOUNT_ID),
        (SourceAccount("0012"), Reason.MISSING_INSTITUTION),
        (SourceAccount("0012", "", "ORG-A"), Reason.MISSING_INSTITUTION),
        (SourceAccount("0012", "", None, "FID"), Reason.MISSING_INSTITUTION),
    ],
)
def test_missing_evidence_does_not_guess_even_with_a_single_mapping(source, reason):
    mapping = AccountBinding(SourceAccount("0012", "0001", "ORG-A", "FID"), "target")
    assert resolve_account(source, [mapping]) == AccountResolution(reason)


@pytest.mark.parametrize("same_target", [True, False])
def test_duplicate_bindings_fail_closed_in_both_orders(same_target):
    source = SourceAccount("0012", "0001")
    bindings = [
        AccountBinding(source, "target"),
        AccountBinding(source, "target" if same_target else "other"),
    ]
    for snapshot in (bindings, reversed(bindings)):
        assert resolve_account(source, snapshot) == AccountResolution(
            Reason.DUPLICATE_MAPPING
        )


def test_routing_and_fi_matching_different_rows_is_ambiguous():
    source = SourceAccount("0012", "0001", "ORG", "FID")
    bindings = [
        AccountBinding(SourceAccount("0012", "0001"), "target"),
        AccountBinding(SourceAccount("0012", None, "ORG", "FID"), "other"),
    ]
    assert resolve_account(source, bindings) == AccountResolution(
        Reason.DUPLICATE_MAPPING
    )
    assert resolve_account(
        source,
        bindings,
        explicit_sure_account_id="target",
        available_sure_account_ids={"target"},
    ) == AccountResolution(Reason.DUPLICATE_MAPPING)


@pytest.mark.parametrize(
    "contradictory",
    [
        SourceAccount("0012", "0001", "OTHER-ORG", "FID"),
        SourceAccount("0012", "0002", "ORG", "FID"),
    ],
)
def test_matched_route_cannot_overrule_conflicting_institution_evidence(contradictory):
    source = SourceAccount("0012", "0001", "ORG", "FID")
    assert resolve_account(source, [AccountBinding(contradictory, "target")]) == (
        AccountResolution(Reason.CONFLICTING_INSTITUTION)
    )


def test_csv_explicit_selection_requires_a_known_target():
    unknown = SourceAccount()
    assert resolve_account(unknown, [], explicit_sure_account_id="selected") == (
        AccountResolution(Reason.UNKNOWN_TARGET)
    )
    assert resolve_account(
        unknown,
        [],
        explicit_sure_account_id="selected",
        available_sure_account_ids={"other"},
    ) == AccountResolution(Reason.UNKNOWN_TARGET)
    assert resolve_account(
        unknown,
        [],
        explicit_sure_account_id="selected",
        available_sure_account_ids={"selected"},
    ) == AccountResolution(Reason.EXPLICIT, "selected")


def test_explicit_selection_cannot_silently_override_an_existing_mapping():
    source = SourceAccount("0012", "0001", account_kind="bank", account_type="CHECKING")
    mapping = AccountBinding(source, "mapped")
    assert resolve_account(
        source,
        [mapping],
        explicit_sure_account_id="selected",
        available_sure_account_ids={"mapped", "selected"},
    ) == AccountResolution(Reason.EXPLICIT_CONFLICT)
    assert resolve_account(source, [mapping], available_sure_account_ids=set()) == (
        AccountResolution(Reason.UNKNOWN_TARGET)
    )


def test_source_and_target_ids_do_not_appear_in_repr():
    source = SourceAccount(
        "synthetic-private-account",
        "synthetic-private-bank",
        account_kind="bank",
        account_type="CHECKING",
        branch_id="synthetic-private-branch",
        account_key="synthetic-private-key",
    )
    binding = AccountBinding(source, "synthetic-private-target")
    resolution = resolve_account(source, [binding])
    assert all(
        "synthetic-private" not in repr(value)
        for value in (source, binding, resolution)
    )


def _bank_source(**kwargs):
    return replace(
        SourceAccount("0012", "0001", account_kind="bank", account_type="CHECKING"),
        **kwargs,
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"account_kind": "credit_card"},
        {"account_type": "SAVINGS"},
        {"branch_id": "9"},
        {"account_key": "7"},
    ],
)
def test_contradictory_qualifiers_distinguish_other_accounts(changes):
    source = _bank_source(branch_id="09", account_key="07")
    distinct = AccountBinding(replace(source, **changes), "other")
    matching = AccountBinding(source, "target")
    for bindings in ([distinct, matching], [matching, distinct]):
        assert resolve_account(source, bindings) == AccountResolution(
            Reason.MATCHED, "target"
        )
    assert resolve_account(source, [distinct]) == AccountResolution(
        Reason.CONFLICTING_QUALIFIER
    )
    assert resolve_account(
        source,
        [distinct],
        explicit_sure_account_id="other",
        available_sure_account_ids={"other"},
    ) == AccountResolution(Reason.CONFLICTING_QUALIFIER)


@pytest.mark.parametrize(
    "field", ["account_kind", "account_type", "branch_id", "account_key"]
)
@pytest.mark.parametrize("missing_from_source", [True, False])
def test_missing_qualifier_cannot_downgrade_match(field, missing_from_source):
    complete = _bank_source(branch_id="09", account_key="07")
    partial = replace(complete, **{field: None})
    source, stored = (partial, complete) if missing_from_source else (complete, partial)
    binding = AccountBinding(stored, "target")
    assert resolve_account(source, [binding]) == AccountResolution(
        Reason.UNCONFIRMED_QUALIFIERS
    )
    assert resolve_account(
        source,
        [binding],
        explicit_sure_account_id="target",
        available_sure_account_ids={"target"},
    ) == AccountResolution(Reason.UNCONFIRMED_QUALIFIERS)


def test_qualified_bank_needs_type_but_not_branch_or_key_universally():
    complete = _bank_source()
    incomplete = replace(complete, account_type="")
    assert resolve_account(
        complete, [AccountBinding(complete, "target")]
    ) == AccountResolution(Reason.MATCHED, "target")
    assert resolve_account(
        incomplete, [AccountBinding(incomplete, "target")]
    ) == AccountResolution(Reason.UNCONFIRMED_QUALIFIERS)


def test_legacy_binding_requires_manual_attestation_for_the_same_target():
    source = _bank_source()
    legacy = AccountBinding(SourceAccount("0012", "0001"), "legacy")
    assert resolve_account(source, [legacy]) == AccountResolution(
        Reason.LEGACY_ATTESTATION_REQUIRED
    )
    assert resolve_account(
        source,
        [legacy],
        explicit_sure_account_id="legacy",
        available_sure_account_ids={"legacy"},
    ) == AccountResolution(Reason.EXPLICIT, "legacy")
    matching = AccountBinding(source, "current")
    assert resolve_account(source, [legacy, matching]) == AccountResolution(
        Reason.DUPLICATE_MAPPING
    )


def test_missing_source_branch_cannot_pick_arbitrarily_between_qualified_mappings():
    source = _bank_source()
    choices = [
        AccountBinding(replace(source, branch_id="01"), "east"),
        AccountBinding(replace(source, branch_id="02"), "west"),
    ]
    assert resolve_account(source, choices) == AccountResolution(
        Reason.DUPLICATE_MAPPING
    )


def test_legacy_attestation_cannot_downgrade_contradictory_qualified_mapping():
    source = _bank_source()
    legacy = AccountBinding(SourceAccount("0012", "0001"), "legacy")
    savings = AccountBinding(replace(source, account_type="SAVINGS"), "other")
    for bindings in ([legacy, savings], [savings, legacy]):
        assert resolve_account(
            source,
            bindings,
            explicit_sure_account_id="legacy",
            available_sure_account_ids={"legacy"},
        ) == AccountResolution(Reason.CONFLICTING_QUALIFIER)
