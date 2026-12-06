# OFX and QFX source metadata

Each parsed bank or credit-card row includes a `source` object alongside the
existing fields consumed by the worker. The data is local to the parser result;
the worker does not save or log the source object or send it to Sure.

The default parser used by the worker still rejects an entire statement before
any Sure lookup or write if a row has no FITID or a blank FITID. Only callers
using the explicit `OfxParser.parse(..., allow_missing_fitid_for_inspection=True)`
option can inspect those rows; never feed inspection results to automatic
delivery. Existing nonblank placeholders remain diagnostic-only in this
change: it does not alter their legacy delivery behavior. A future review
flow can decide disposition without losing the source evidence.

- `bank_id`, `institution_org`, `institution_fid`, `intu_bid` and
  `account_id` preserve the supplied account identifiers. Missing identifiers
  stay absent; the parser does not choose an account mapping.
- `account_evidence` is a private `SourceAccount` object for the shared account
  resolver. It uses an unambiguous `BANKACCTFROM` or `CCACCTFROM` of the matching
  statement kind. Bank evidence can include `ACCTTYPE`, `BRANCHID` and
  `ACCTKEY`; card evidence can include `ACCTKEY`. Optional fields are not
  inferred. Correctly scoped transfer-recipient fields in a transaction are
  not source evidence; other off-aggregate identity fields remain ambiguous.
  A unique FI in the sign-on response may supply `ORG` and `FID`;
  neither legacy metadata nor `INTU.BID` is a fallback for the resolver.
  `account_evidence_status` is `observed`, `missing` or `ambiguous`. Only
  `observed` provides an object, which can still lack fields required by the
  resolver. Do not fall back to legacy fields when evidence is missing or
  ambiguous. The existing live worker routing behavior is unchanged.
- `currency` is the statement currency in uppercase, or absent.
- `statement_number` is the one-based position in the parser's statement
  list, and `row_number` is the one-based transaction position within that
  statement. These are positions in parsed input, not source line numbers.
- `posted_at`, `user_at`, `raw_payee` and `raw_memo` preserve the fields
  separately as read by ofxparse. `declared_start` and `declared_end` are the
  declared dates, not dates calculated from transactions. Even when both are
  present, they are not proof of complete or unfiltered coverage.
- `ledger_balance` and `ledger_balance_at` report the closing ledger balance
  and date when provided, including an explicit zero balance.
- `posted_on`, `declared_start_on`, `declared_end_on` and `ledger_balance_on`
  are calendar-date projections of the corresponding parsed timestamps (or
  absent when no date is known). Use these rather than the timestamps for
  date-only balance and coverage checks.

Use `source.fitid` rather than the legacy top-level `transaction_id` when
considering an identifier. A non-null value is only a candidate, not a
global ID or a match decision. A candidate may be compared only within a
confirmed source account and currency. `raw_fitid` retains the parser's
trimmed value, including placeholders. If a row contains multiple FITID tags,
`ambiguous_fitids` preserves those values.

| FITID status | Meaning |
| --- | --- |
| `unique` | A candidate reference has no duplicates in the applicable scope of this file. |
| `missing` | No FITID tag was supplied. |
| `placeholder` | Blank, `0`, `NONE`, `NULL`, or `N/A` (case-insensitive). |
| `repeated` | The same reference appears on rows with equal transaction fields. |
| `conflicting` | The same reference appears on differing rows, or multiple references were present on a single row. |

Duplicate detection here is file-local. It uses account and currency when
identifiable; otherwise, diagnostics are limited to the current statement.
The parser retains all rows for both repeated and conflicting references
and does not automatically merge rows with either identical or different IDs.
Reconciliation must handle matching, ambiguity, and identifier changes across
files, and persistence must keep the original observations.

Qualifier placement follows [OFX 2.2, sections 11.3.1 and 11.3.2](https://www.financialdataexchange.org/common/Uploaded%20files/OFX%20files/OFX%202.2.pdf).
