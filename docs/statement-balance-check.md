# Statement balance checks

`core.statement_balance.check_statement_balance` is a pure check over one
statement, one account, and one currency. Pass opening and closing ledger
balances, along with signed posted transactions and affirmative evidence that
the full window is covered. All amounts must use the same ledger sign
convention. The opening day is exclusive, the closing day inclusive. If a
source gives intraday cutoffs or unclear coverage, do not round them to whole
days and claim the result is verified. Supply plain Python `date` objects for
balance points, postings, and window boundaries. A raw source `datetime`
returns `failed/invalid_input`, not an out-of-window result. The OFX/QFX adapter in `worker/parsers/ofx_balance.py` reads the parser's
`posted_on` and `ledger_balance_on` projections; it does not convert arbitrary
timestamps passed in their place. Supply rows from one statement in one
parse result, the matching source account and currency, and an independently
obtained opening balance. Before passing `complete=True`, establish that
the source covers every whole day in the window and that its balance points
describe the same ledger. The presence of date projections or declared
statement dates does not establish this. The adapter is not wired into
live imports.

- **Verified:** opening plus signed postings equals the supplied closing
  balance exactly, with no tolerance or implicit rounding.
- **Failed:** the balances disagree, or supplied data is invalid for this
  statement scope. Preserve the evidence and require review.
- **Unavailable:** missing balance, unconfirmed coverage, or balance dates
  that do not align with the window. This is not a failure or a verified result.
  Never substitute zero for a missing opening balance or treat the earliest
  and latest transaction dates as proof of coverage.

Preserve each genuine posting, including identical repeated amounts. Convert
source amounts to finite Decimals directly from strings upstream. The checker
uses a Decimal context sized to the inputs and rejects coefficient lengths
and absolute exponents over 1,000 so malformed inputs cannot request unlimited
arithmetic precision.

This module does not guess source semantics, collect balance evidence, log
amounts, or store overrides. The future ingestion pipeline must prevent
delivery on a failed result until an explicit, durably recorded override
captures the reason, actor, timestamp, and exact failed statement/check.
A failed result should remain failed even when an operator permits delivery.
CSV and OFX evidence extraction and history are separate integration work.
