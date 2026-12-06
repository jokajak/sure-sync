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
- A CSV layout/profile is not proof of bank or account ownership. When
  stable evidence is unavailable, ask the operator for the target. Supply
  the result as `explicit_sure_account_id`, plus an allowlist of current
  accessible targets from a trusted caller. Do not promote a value from
  the uploaded file to an explicit selection. A selection cannot bypass
  a duplicate/conflicting mapping or override an existing matched target.
- IDs are opaque strings. Preserve case, leading zeroes, and punctuation.
  Blank strings count as missing, not as wildcards. A duplicate matching
  mapping is unresolved, even when both rows name the same target.

The return value contains a reason and a target only on success. Keep the
source IDs private and avoid adding them to logs or errors. Reconciliation
and delivery must wait on confirmed account resolution. This helper does
not wire the legacy worker, add schema constraints or FI columns, migrate
legacy card mappings, or define a CLI workflow; those are follow-ups in #10.
