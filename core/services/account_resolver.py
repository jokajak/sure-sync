"""Pure account routing; no logging, database access, or Sure API calls."""

from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from enum import StrEnum


def _present(value: str | None) -> bool:
    # Blank means unavailable. Otherwise identifiers are opaque: comparison
    # must not trim, case-fold, or discard leading zeroes.
    return isinstance(value, str) and bool(value.strip())


@dataclass(frozen=True, slots=True)
class SourceAccount:
    """Stable account evidence from one statement or a stored mapping."""

    account_id: str | None = field(default=None, repr=False)
    bank_id: str | None = field(default=None, repr=False)
    institution_org: str | None = field(default=None, repr=False)
    institution_fid: str | None = field(default=None, repr=False)
    # Adapter tokens for BANKACCTFROM / CCACCTFROM; no inferred kind.
    account_kind: str | None = field(default=None, repr=False)
    account_type: str | None = field(default=None, repr=False)
    branch_id: str | None = field(default=None, repr=False)
    account_key: str | None = field(default=None, repr=False)

    @property
    def _qualifiers(self) -> tuple[str | None, ...]:
        return tuple(
            value if _present(value) else None
            for value in (
                self.account_kind,
                self.account_type,
                self.branch_id,
                self.account_key,
            )
        )

    @property
    def _fi(self) -> tuple[str, str] | None:
        org = self.institution_org
        fid = self.institution_fid
        if org is None or fid is None or not _present(org) or not _present(fid):
            return None
        return org, fid

    @property
    def _routing(self) -> str | None:
        return self.bank_id if _present(self.bank_id) else None

    @property
    def _has_institution(self) -> bool:
        return self._routing is not None or self._fi is not None


@dataclass(frozen=True, slots=True)
class AccountBinding:
    source: SourceAccount = field(repr=False)
    sure_account_id: str = field(repr=False)


class AccountResolutionReason(StrEnum):
    MATCHED = "matched"
    EXPLICIT = "explicit"
    MISSING_ACCOUNT_ID = "missing_account_id"
    MISSING_INSTITUTION = "missing_institution"
    NO_MAPPING = "no_mapping"
    DUPLICATE_MAPPING = "duplicate_mapping"
    CONFLICTING_INSTITUTION = "conflicting_institution"
    CONFLICTING_QUALIFIER = "conflicting_qualifier"
    UNCONFIRMED_QUALIFIERS = "unconfirmed_qualifiers"
    LEGACY_ATTESTATION_REQUIRED = "legacy_attestation_required"
    UNKNOWN_TARGET = "unknown_target"
    EXPLICIT_CONFLICT = "explicit_conflict"


@dataclass(frozen=True, slots=True)
class AccountResolution:
    reason: AccountResolutionReason
    sure_account_id: str | None = field(default=None, repr=False)


def _compare_institutions(
    left: SourceAccount, right: SourceAccount
) -> tuple[bool, bool]:
    """Return whether any scope matches and whether any comparable scope conflicts."""
    comparable = tuple(
        (a, b)
        for a, b in ((left._routing, right._routing), (left._fi, right._fi))
        if a is not None and b is not None
    )
    return (
        any(a == b for a, b in comparable),
        any(a != b for a, b in comparable),
    )


def _compare_qualifiers(
    source: SourceAccount, binding: SourceAccount
) -> AccountResolutionReason:
    reason = AccountResolutionReason
    observed = source._qualifiers
    stored = binding._qualifiers
    if not any(stored):
        return reason.LEGACY_ATTESTATION_REQUIRED
    if any(
        left is not None and right is not None and left != right
        for left, right in zip(observed, stored, strict=True)
    ):
        return reason.CONFLICTING_QUALIFIER
    kind, account_type, *_ = stored
    if (
        observed != stored
        or kind not in {"bank", "credit_card"}
        or (kind == "bank" and account_type is None)
    ):
        return reason.UNCONFIRMED_QUALIFIERS
    return reason.MATCHED


def resolve_account(
    source: SourceAccount,
    bindings: Iterable[AccountBinding],
    *,
    explicit_sure_account_id: str | None = None,
    available_sure_account_ids: Collection[str] | None = None,
) -> AccountResolution:
    """Route a statement only on an exact, unambiguous source mapping.

    An explicit target must come from a trusted operator selection (not from
    file contents) and from a caller-supplied list of available targets.
    An explicit target cannot override ambiguous or contradictory mappings or
    supply missing evidence for a qualified binding. For an unqualified legacy
    binding, the caller must independently verify the complete source identity
    against the target before supplying an explicit selection.
    A supplied available-target list also validates automatic matches.
    """
    reason = AccountResolutionReason
    matches: list[tuple[AccountBinding, AccountResolutionReason]] = []
    if not _present(source.account_id):
        unresolved_reason = reason.MISSING_ACCOUNT_ID
    elif not source._has_institution:
        unresolved_reason = reason.MISSING_INSTITUTION
    else:
        unresolved_reason = reason.NO_MAPPING
        institution_conflict = False
        qualifier_conflict = False
        for binding in bindings:
            if source.account_id != binding.source.account_id:
                continue
            matches_scope, conflicts_scope = _compare_institutions(
                source, binding.source
            )
            if not matches_scope:
                continue
            institution_conflict |= conflicts_scope
            qualifier_reason = _compare_qualifiers(source, binding.source)
            if qualifier_reason == reason.CONFLICTING_QUALIFIER:
                qualifier_conflict = True
            else:
                matches.append((binding, qualifier_reason))
        # Count mapping rows, not distinct targets: duplicates are malformed
        # configuration even when they currently point to the same account.
        if len(matches) > 1:
            return AccountResolution(reason.DUPLICATE_MAPPING)
        if institution_conflict:
            return AccountResolution(reason.CONFLICTING_INSTITUTION)
        if qualifier_conflict and (not matches or matches[0][1] != reason.MATCHED):
            # A weaker simultaneous candidate cannot override contrary evidence.
            return AccountResolution(reason.CONFLICTING_QUALIFIER)
        if matches and matches[0][1] == reason.UNCONFIRMED_QUALIFIERS:
            return AccountResolution(reason.UNCONFIRMED_QUALIFIERS)

    if explicit_sure_account_id is not None:
        if matches and matches[0][0].sure_account_id != explicit_sure_account_id:
            return AccountResolution(reason.EXPLICIT_CONFLICT)
        if (
            not _present(explicit_sure_account_id)
            or available_sure_account_ids is None
            or explicit_sure_account_id not in available_sure_account_ids
        ):
            return AccountResolution(reason.UNKNOWN_TARGET)
        return AccountResolution(reason.EXPLICIT, explicit_sure_account_id)

    if not matches:
        return AccountResolution(unresolved_reason)
    binding, qualifier_reason = matches[0]
    if qualifier_reason != reason.MATCHED:
        return AccountResolution(qualifier_reason)
    target = binding.sure_account_id
    if not _present(target) or (
        available_sure_account_ids is not None
        and target not in available_sure_account_ids
    ):
        return AccountResolution(reason.UNKNOWN_TARGET)
    return AccountResolution(reason.MATCHED, target)
