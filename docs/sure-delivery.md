# Idempotent delivery to Sure

Issue #7. `TransactionsClient` (`core/clients/transactions_client.py`) can
create transactions in Sure idempotently. The worker does **not** use this yet:
it still calls `create_transaction()` / `TransactionsClient.create()`. The
worker is wired up once the delivery state from #5 (pending, delivered,
failed) exists to record each row's `external_id` and outcome.

## Sure's contract

This was verified against `we-promise/sure` `main`, in
`app/controllers/api/v1/transactions_controller.rb` and
`app/views/api/v1/transactions/_transaction.json.jbuilder`:

- `POST /api/v1/transactions` reads `transaction[external_id]` and
  `transaction[source]`. A blank `external_id` means "no idempotency key".
  `source` defaults to `"api"`, and a `source` without an `external_id` is a
  422.
- When a key is given, Sure first runs
  `account.entries.find_by(external_id:, source:)`. A unique index on
  `(account_id, source, external_id)` backs it. A match returns **200** with
  the existing entry and is not validated again. A new entry returns
  **201**. The losing request in a concurrent insert hits the index
  (`RecordNotUnique`) and gets the winner back with a 200.
- Authorization (`ensure_write_scope`) and the account lookup
  (`writable_by(...).find`) run before the key lookup, so a 401, 403 or 404
  says nothing about whether an earlier request with the key was committed.
- The response renders the transaction at the top level (`show.json.jbuilder`)
  and includes `id`, `external_id`, `source`, `account.id`, `date`,
  `currency` and `amount_decimal`. `amount_decimal` is the stored entry
  amount, unrounded and fixed-point, positive for an outflow and negative for
  an inflow (`calculate_signed_amount`: income and inflow negative, expense
  and outflow positive).
- Every other error in `create` is rescued as a **500**. That includes errors
  raised after the entry was saved, so a 500 is ambiguous.
- Older Sure releases silently drop the unpermitted params and create a new
  entry each time.

sure-sync always sends `source = "sure_sync"` (`SURE_SOURCE`). It never sends
`"api"`, which other API clients share, or a provider name such as `plaid` or
`simplefin`, because Sure scopes some of its own logic by `source`. The
`external_id` is a caller-supplied immutable key. It must not contain
surrounding whitespace, and a blank key is refused locally.

## Capability probe

`supports_idempotency()` sends `GET /transactions?per_page=1` and returns True
only if the returned transaction has the keys `external_id`, `source` and
`amount_decimal`, and `amount_decimal` is a plain fixed-point string. This is
a reliable signal because `_transaction.json.jbuilder` writes
`json.external_id`, `json.source` and `json.amount_decimal ...to_s("F")`
unconditionally, and jbuilder emits a key even when its value is null. A
server that predates those fields therefore lacks the keys.

The probe fails closed. A missing key, a non-fixed-point amount, an error or
an empty transaction list all return False, and nothing is sent. A definite
verdict, where a row was inspected, is cached on the client. An error or an
empty list is not cached, so the next call probes again. A brand-new Sure
family with no transactions cannot be confirmed until it has one.

The probe is a field-shape check only. It shows that the server exposes the
fields, not that its write endpoint enforces the uniqueness semantics, so it
is never a reason to re-send a write whose outcome is unknown (see Retry
rules). Writing a probe entry was rejected as an alternative because it would
leave data in the user's books.

The probe GET and the create POST are sent with `allow_redirects=False`, so
the API key stays on the configured origin. requests strips only
`Authorization` on a cross-host redirect, not `X-Api-Key`.

## Evidence check

A 201 or 200 counts as delivered only if the response matches the request on
every one of these:

- **Identity:** `external_id` and `source` echo exactly what was sent. If they
  don't, the server ignored the params and may have created an entry that is
  not deduplicated. The result is review with code
  `sure_idempotency_unsupported`, and the cached probe verdict is revoked.
- **Account:** `account.id` equals the requested `account_id`, compared
  case-insensitively.
- **Fields fixed at creation:**
  - `date` equals the date sent.
  - `currency` equals the currency sent. This is checked only when a currency
    was sent; otherwise Sure uses the family currency, which the client
    cannot predict.
  - `amount_decimal` equals, as a Decimal, the signed amount Sure computes
    from the amount and nature that were sent.

Any other mismatch is review with code `sure_replay_mismatch`, and
`mismatched_fields` names the fields. Examples are a reused key, or an entry
edited or moved in Sure after it was created. A review keeps `remote_id`, is
never reported as delivered or existing, and is never retried. A person
decides what happens next.

## Results

`create_idempotent(transaction, external_id)` sends one request and returns a
`CreationResult`:

| status      | meaning                                                         |
|-------------|-----------------------------------------------------------------|
| `created`   | 201 and the evidence matches; `remote_id` is set                |
| `existing`  | 200 and the evidence matches; `is_duplicate=True`, `remote_id` set |
| `review`    | 200 or 201 whose evidence does not match; `code`, `remote_id` and `mismatched_fields` are set |
| `ambiguous` | may or may not have been applied (see below)                    |
| `failed`    | definitely not applied; see `code`                              |

If the probe has not confirmed support, nothing is sent and the call returns
`failed` with `code = sure_idempotency_unsupported:probe`. Local validation
failures (a missing field, an unsupported amount, a blank `external_id`)
return `invalid_transaction`.

## Retry rules

`deliver_with_retry(transaction, external_id, attempts=3, backoff=1.0)`
returns a `DeliveryResult` whose `state` is one of:

- `created`
- `existing`
- `ambiguous`
- `review:<code>`, where `<code>` is `sure_replay_mismatch` or
  `sure_idempotency_unsupported`
- `failed:<code>`, where `<code>` comes from the closed grammar in
  `core/helpers/errors.py`

`is_safe_delivery_state` validates the state.

It runs only after the probe has confirmed support. It retries only an attempt
that provably never reached the server, and always resends exactly the same
`external_id`. The only retried case is a **connect failure**:
`requests.ConnectTimeout`, or a `ConnectionError` whose cause is urllib3's
`NewConnectionError`, such as a refused connection or a DNS failure. A proxy
error counts as ambiguous instead. The delay doubles from `backoff`, or
`backoff` can be a callable. If connect failures use up `attempts`, the
result is `failed:sure_api_error:connection`.

These outcomes are **terminal ambiguous**. Delivery stops with `ambiguous` and
nothing more is posted:

- a read timeout;
- a connection lost after connecting;
- a **429**;
- any 5xx, including 503;
- a 2xx other than 200 or 201;
- a 200 or 201 without a readable body or `id`.

A 429 on the POST is not treated as proof that the write was rejected before
it ran. RFC 6585 §4 defines a rate-limit response, not where or when the
request was rejected. The Sure origin is configurable, so an intermediary may
have forwarded the write before answering, and the field probe cannot verify
that. No supported, documented way exists to prove a pre-write rejection for
a given deployment, so the conservative default applies.

The 429's `Retry-After` is parsed and returned as
`DeliveryResult.retry_after_seconds` (also on `CreationResult`). It guides
only when a later **read-only** reconciliation check runs, never another
POST. Two forms are accepted:

- an ASCII integer number of seconds (`[0-9]+` after trimming);
- a valid HTTP date, where a past date gives 0.

Anything malformed (a sign, decimals, non-ASCII digits, garbage, an empty
value) gives `None`. A value too long to convert gives `inf`, which callers
should cap. Parsing never raises.

A 429 on the probe GET is read-only. It gives an uncached False, and a later
call probes again.

These outcomes are **terminal failures** and are not retried:

- any 3xx, as `sure_api_error:<status>`; the request was not processed at
  this origin;
- a 4xx other than 429;
- a local validation failure (`invalid_transaction`);
- a refusal by the probe (`sure_idempotency_unsupported:probe`).

A review is terminal too.

Ambiguity is sticky. Once any attempt is ambiguous, the final state is
`ambiguous` whatever follows (`final_delivery_state`). A 401, 403 or 404
cannot prove an earlier attempt was not committed, because Sure checks those
before the key lookup. Resolving an ambiguous delivery is the caller's
decision (#5), for example reconciliation or an operator. It is not an
automatic re-POST.

`sleep` and `clock` are injectable on the `TransactionsClient` constructor.
`sleep` can also be passed per call.

Default log lines carry fixed event codes only, for example
`txn.probe idempotency=supported reason=ok`, `txn.deliver created attempt=1`,
`txn.deliver retry attempt=2 reason=connect`,
`txn.deliver failed code=sure_api_error:422 attempts=1`,
`txn.deliver ambiguous attempts=1`,
`txn.deliver mismatch code=sure_replay_mismatch fields=amount`,
`txn.deliver review code=sure_replay_mismatch attempts=1` and
`txn.deliver refused code=sure_idempotency_unsupported:probe`. The payee,
amount, account, `external_id`, response bodies and URLs go to
`log_sensitive()` only.

## Caveats for the caller (#5)

- **Remote deletion.** If a user deletes the entry in Sure, a later request
  with the same key creates it again. The caller must not re-deliver a row
  already marked delivered. Re-delivering is for a row that is still pending,
  never for re-syncing.
- **Per-account scope.** The key is unique per Sure account. Changing an
  account mapping and delivering again creates a new entry in the new
  account.
- **Legacy rows.** Transactions created by earlier sure-sync releases have no
  `external_id`, so this contract cannot deduplicate them. Bootstrapping them
  belongs to #5 and #6. Until then the worker keeps the content-based
  `exists()` check.
- **Older servers.** On a server without the contract, `create_idempotent` and
  `deliver_with_retry` refuse to send anything. Callers should fall back to
  the legacy path or stop.
