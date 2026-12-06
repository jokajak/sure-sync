# Resolving a source account

`core.services.account_resolver` is a read-only decision helper. Construct one
`SourceAccount` per statement and one per saved mapping. Pass the mapping
rows as `AccountBinding` values, preserving duplicates rather than building a
last-wins dictionary first. The helper does not reload or change mappings.

- For OFX/QFX, use parser metadata `account_id`, `bank_id`, and, when
  present, `institution_org` plus `institution_fid`. An exact routing ID
  or the full OFX FI pair can qualify the exact account ID. If two
  comparable institution keys disagree, a match on one cannot override
  the conflict on the other. Never substitute a display name, a masked
  number, an FI component alone, or the sign-on provider hint for a stable
  institution scope. Empty routing fields are expected on some card
  exports. Without a complete FI pair they are not enough to auto-route.
- Qualify the account evidence with the parser's aggregate kind (`bank`
  for `BANKACCTFROM`, `credit_card` for `CCACCTFROM`), `ACCTTYPE` as
  `account_type`, `BRANCHID` as `branch_id`, and `ACCTKEY` as
  `account_key` when supplied. For an automatic match, kind must be known
  and bank accounts must have matching types. Branch and key are not
  required by default, but when supplied on either side they must be
  confirmed on the other. A known unequal qualifier makes that candidate
  a different account; missing evidence does not make a candidate safe.
- A CSV layout/profile is not proof of bank or account ownership. When
  stable evidence is unavailable, ask the operator for the target. Supply
  the result as `explicit_sure_account_id`, plus an allowlist of current
  accessible targets from a trusted caller. Do not promote a value from
  the uploaded file to an explicit selection. A selection cannot bypass
  a duplicate/conflicting mapping or override an existing matched target.
- An otherwise unique legacy binding with **none** of the account
  qualifiers is not eligible for automatic matching. An operator can
  attest for one import by independently checking the statement's
  institution, full account identity (including its applicable kind,
  type, branch and key) and Sure target against trusted local records,
  and explicitly selecting the same available target. This does not
  upgrade the persisted binding. A partially qualified binding requires
  actual matching evidence rather than attestation through a target ID.
- IDs are opaque strings. Preserve case, leading zeroes, and punctuation.
  Blank strings count as missing, not as wildcards. A duplicate matching
  mapping is unresolved, even when both rows name the same target.

The return value contains a reason and a target only on success. Keep the
source IDs private and avoid adding them to logs or errors. Reconciliation
and delivery must wait on confirmed account resolution. This helper does
not wire the legacy worker, add schema constraints or evidence columns, migrate
legacy card mappings, or define a CLI workflow; those are follow-ups in #10.

Account aggregate reference: [FDX OFX Banking specification 2.3](https://financialdataexchange.org/wp-content/uploads/2025/12/OFX-Banking-Specification-v2.3.pdf).
