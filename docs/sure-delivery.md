# Idempotent delivery to Sure

Issue #7. `TransactionsClient` (`core/clients/transactions_client.py`) can
create transactions in Sure idempotently, and `core/services/delivery.py`
joins it to the persisted delivery state from #5 (see
[Durable delivery](#durable-delivery)). The worker does **not** use either
yet: it still calls `create_transaction()` / `TransactionsClient.create()`.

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
empty list is not cached, so the next call probes again.

### Bootstrap write (empty family)

A brand-new Sure family has no row to inspect, so the probe alone could never
confirm it and the first transaction could never be delivered (issue #96).
`idempotency_gate()` therefore grants a **bootstrap**: one keyed
(`external_id` + `source`) write that goes out although support is not yet
confirmed. `supports_idempotency()` itself never grants one and still returns
False for an empty family.

Rules:

- **Only the probe reason `empty`** qualifies. `missing_keys`, `malformed`,
  `error` (including a 429 or any non-200) and `amount_not_fixed_point` stay
  refused exactly as before.
- **Why it is safe:** an empty family has nothing the write could duplicate,
  and the write carries the key. If the server honours the key, nothing is
  lost; if it ignores the key, the single resulting entry is detected below.
- **One attempt.** No retry of any kind, not even a connect failure, whatever
  `attempts` says.
- **One in flight per client.** The slot is guarded by the probe lock. A
  concurrent caller is refused (`sure_idempotency_unsupported:probe`) with
  nothing written or sent, exactly as for an unconfirmed server.
- **Success:** a 201/200 whose evidence matches triggers an immediate
  re-probe (`refresh`). The family now has a row, so the verdict is definite.
  If supported it is cached and delivery continues normally
  (`txn.probe idempotency=supported reason=ok after=bootstrap`). If it is
  not (for example `missing_keys`: the server ignored the key), the probe is
  revoked and the bootstrap's own result becomes
  `review:sure_idempotency_unsupported`, like an echo mismatch; every later
  delivery is refused. A re-probe that merely errors leaves the verdict
  uncached and the result `created`.
- **Ambiguous or review outcome** (timeout, 5xx, lost connection, evidence
  mismatch): the bootstrap is spent. It is never resent and this client never
  grants another one. If the write did land, the next probe sees a keyed row
  and decides on its own evidence; if the family is still empty, deliveries
  stay refused.
- **Proven no-write failure** (connect failure, 401/403/422 with Sure's
  error body) or a local refusal before sending (`invalid_transaction`): the
  slot is freed and a later bootstrap may be granted.
- The gate is held by `deliver_canonical` across the intent commit and the
  send, so a refused caller writes no delivery row. Default log lines:
  `txn.probe idempotency=bootstrap reason=empty`,
  `delivery.deliver bootstrap`.

Limits: the guard is per client instance. Two processes (or clients) that
probe the same empty family at the same moment can each bootstrap once, and
two different keys are two entries. Run one delivery process per Sure
family for the first transaction, or accept at most one extra bootstrap
entry per process.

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

**Principle:** `failed` means a later run may send the transaction again, so it
needs positive evidence that nothing was written. Every other response from
the server is a sticky `ambiguous`, which is resolved by reconciliation and
never by an automatic re-POST.

`create_idempotent(transaction, external_id)` sends one request and returns a
`CreationResult`:

| status      | when                                                            |
|-------------|-----------------------------------------------------------------|
| `created`   | 201 and the evidence matches; `remote_id` is set                |
| `existing`  | 200 and the evidence matches; `is_duplicate=True`, `remote_id` set |
| `review`    | 200 or 201 whose evidence does not match; `code`, `remote_id` and `mismatched_fields` are set |
| `failed`    | nothing was written: a connect failure (`sure_api_error:connection`); 401, 403 or 422 carrying Sure's own error body (`sure_api_error:<status>`); a local refusal (`invalid_transaction`, `sure_idempotency_unsupported:probe`) |
| `ambiguous` | everything else: a read timeout, a connection lost after connecting, any 3xx, 429, any other 4xx, a 401/403/422 without Sure's error body, any 5xx, a 2xx other than 200/201, and an unreadable 200/201 |

### Which 4xx count as failed

Only statuses that Sure's create action (we-promise/sure `main`) produces
before anything is written count as failed. The response must also show it
came from Sure: `Content-Type: application/json`, and a JSON object whose
`error` is the code Sure renders for that status. An intermediary's page with
the same status is `ambiguous`.

**Deployment requirement.** This classification trusts that a response with
Sure's error signature really came from Sure for *this* request. The
configured origin, and any proxy, gateway or load balancer in front of it,
must pass Sure's responses through unchanged. It must never rewrite or
synthesise a forwarded POST's response into one of these 401/403/422
signatures, for example after an upstream timeout. A deployment that does so
breaks the no-write evidence, and must not use this client.

| status | `error`              | evidence (`app/controllers/api/v1/`) |
|--------|----------------------|--------------------------------------|
| 401    | `unauthorized`       | before_action `authenticate_request!` (`base_controller.rb` 50, 78–82, 135–146, 199–202). A `DoorkeeperError` raised inside `create` hits its catch-all instead (a 500). |
| 403    | `insufficient_scope` | before_action `ensure_write_scope` (`transactions_controller.rb` 14, 306–308; `base_controller.rb` 223–244). |
| 422    | `validation_failed`  | Every 422 in `create` is rendered before `@entry.save`, or after it returned false and rolled back (`transactions_controller.rb` 73–80, 82–89, 97–101, 115–119). Also the `set_user_modified` before_action (20, 323–325; `base_controller.rb` 67, 332–334), and a key held by a non-transaction entry (480–487), which is reached from the lookup at 93 or after a `RecordNotUnique` rollback (122–124) and so is never an entry this request saved. Nothing after a successful save renders a 422: errors there hit the catch-all (128–135), a 500. |

These look like pre-write errors but are `ambiguous`:

- **404:** the account lookup at line 91 raises `RecordNotFound` inside
  `create`, and the catch-all turns it into a 500. A 404 therefore does not
  come from this action.
- **400:** `ParameterMissing` is raised only inside `create`, so it is also a
  500.
- **429:** ambiguous by policy (see below), even though Sure's own rate limiter
  is a before_action (`base_controller.rb` 55, 156–190).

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

It runs only after the probe has confirmed support (or as the single,
unretried bootstrap write into an empty family). It retries only an attempt
that provably never reached the server, and always resends exactly the same
`external_id`. The only retried case is a **connect failure**:
`requests.ConnectTimeout`, or a `ConnectionError` whose cause is urllib3's
`NewConnectionError`, such as a refused connection or a DNS failure. A proxy
error counts as ambiguous instead. The delay doubles from `backoff`, or
`backoff` can be a callable. If connect failures use up `attempts`, the
result is `failed:sure_api_error:connection`.

Everything other than a connect failure is terminal. These outcomes end
delivery as **ambiguous**, and nothing more is posted:

- a read timeout;
- a connection lost after connecting;
- any **3xx**: redirects are not followed, so nothing is forwarded, but the
  origin may have processed the POST before redirecting (303 See Other, RFC
  9110 §15.4.4);
- a **429**;
- any other 4xx, and a 401/403/422 without Sure's error body;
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

These outcomes are **terminal failures**. They are not retried in this run,
and a future run may send the transaction again:

- 401, 403 or 422 carrying Sure's error body (see the table above);
- a local validation failure (`invalid_transaction`);
- a refusal by the probe (`sure_idempotency_unsupported:probe`).

A review is terminal too.

Ambiguity is sticky. Once any attempt is ambiguous, the final state is
`ambiguous` whatever follows (`final_delivery_state`). A later 401, 403 or
422 could not prove an earlier attempt was not committed: Sure checks
authorization before the key lookup. Resolving an ambiguous delivery is the caller's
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
- **Older servers: stop and reconcile; never fall back automatically.** On a
  server without the contract, `create_idempotent` and `deliver_with_retry`
  refuse to send anything (`sure_idempotency_unsupported:probe`). The default
  for callers is to stop and reconcile, not to switch to the legacy `create()`
  path:
  - A probe can be revoked *after* a keyed write: a server that ignored the
    key may already have created the entry (`review:sure_idempotency_unsupported`).
    Falling back then would create a duplicate.
  - Never use the legacy path for a row once a keyed attempt may have reached
    Sure: any outcome other than a local refusal before sending, including
    `ambiguous` and `review`.
  - An explicit legacy path is only for rows independently known never to
    have been sent, and only when an operator chooses it.

## Durable delivery

`core/services/delivery.py` delivers one canonical transaction
(`canonical_transaction`, #5) and records every step in the `delivery` table,
so a crash or an unknown outcome never leads to a re-send. It is not wired
into the worker, web or CLI yet.

### `deliver_canonical(engine, client, canonical_id, sure_account_id, *, text)`

1. **Payload.** Date, signed amount and currency come from the canonical row.
   Its amount is signed as in the statement (positive = money into the
   account, like OFX `TRNAMT`), so it is sent as an absolute amount plus a
   nature, exactly like `Transaction.from_ofx_data`. Every source must use
   that convention: a CSV adapter whose export signs amounts the other way
   (or uses separate debit/credit columns) must normalize them before
   planning, so a positive canonical amount is always an inflow. The
   canonical row stores only a normalized `description_key`, never the
   payee, so the display text (`DeliveryText(name, description=None,
   notes=None)`) must be passed by the caller. A blank name, an amount Sure
   cannot store, a blank Sure account or an unknown canonical raises `DeliveryInputError`/`ProvenanceError` before
   anything is written or sent. The name is not part of the evidence check.
2. **Capability.** `idempotency_gate()` (a read-only GET). If support is
   not confirmed the result is `refused`: no delivery row is written and
   nothing is posted. There is no fallback to the legacy `create()`. The only
   exception is the single-attempt [bootstrap write](#bootstrap-write-empty-family)
   into an empty Sure family.
3. **Intent.** `begin_delivery` commits the `pending` row (attempt *n*)
   before the POST. A second caller for the same canonical, while one is
   pending, ambiguous or succeeded, gets `IllegalDeliveryTransition` and
   sends nothing, so concurrent deliveries post at most once.
4. **Send.** `deliver_with_retry(transaction, external_id=canonical_id)` with
   `source = "sure_sync"` (only connect failures are retried).
5. **Record** (compare-and-set on the attempt number):

| client state | stored | `DeliveryStatus` |
|---|---|---|
| `created`, `existing` (with a remote id) | `succeeded`, `remote_id` | `delivered` |
| `failed:sure_api_error:connection` | `failed`, `connection_error` | `failed` |
| `failed:sure_api_error:401/403/422` | `failed`, `http_client_error` | `failed` |
| `failed:invalid_transaction` | `failed`, `invalid_payload` | `failed` |
| `failed:sure_idempotency_unsupported:probe` | `failed`, `idempotency_unsupported` | `failed` |
| `review:*` | `ambiguous`, `review_required` | `review` |
| `ambiguous`, or anything else | `ambiguous` | `ambiguous` |

`failed` is used only for the client's definite no-write cases; an
unrecognised failure code is stored as `ambiguous`. An exception raised by
the client after the intent was committed also leaves the row `ambiguous`
and is re-raised. If another worker changed the row first (see `stale_after`
below), nothing is overwritten and the outcome reports the row as found with
`raced=True`.

The result is a `DeliveryOutcome` (status, stored state, attempt, remote id,
the client's safe state as `code`, number of POSTs).

### `recover_deliveries(engine, client, *, stale_after=5 min, window_days=None)`

Recovery is **read-only towards Sure**: it never POSTs, whatever the lookup
says. It reads with `TransactionsClient.find_by_external_id`. Sure's list
endpoint has no `external_id` filter, so it lists the Sure account between
the canonical date ± `window_days` (default 7), with no name, amount or type
filter, and keeps the rows whose `external_id` and `source` are exactly
ours. It returns `found` (one row, matching account, date, currency and
signed amount), `mismatch` (one row that differs, or more than one:
`duplicate`), `absent`, or `unknown` (an error, a non-200, a malformed body,
rows without the `external_id`/`source` keys, or more than 50 pages).

Rows not updated for `stale_after` (so no running delivery owns them):

- **`pending`**: the request may have been sent. It becomes `ambiguous`
  (`mark_ambiguous`) and is resolved as below.
- **`ambiguous`**:
  - `found` -> `succeeded` with that remote id. A rename in Sure does not
    matter: the match is by key and creation-time fields.
  - `mismatch` -> left `ambiguous`, action `review` (`evidence_mismatch`).
  - `absent` -> left `ambiguous`, action `review` (`absent_unconfirmed`,
    or `review_required` if an earlier answer already needed review).
  - `unknown` -> left `ambiguous`, action `unresolved` (`lookup_unknown`).

Why an absent entry is never re-sent: a lookup miss is **not** proof that
nothing was written. After a lost response a server may have created the
entry without storing the key, while the capability probe still sees a
well-formed list; or the entry may sit outside the date window (a person
moved it), or a write may still be landing. Another POST could then create
a duplicate. Only a positive match settles a row automatically; everything
else is kept `ambiguous` for an operator.

Only definite no-write failures are retried. Those rows are `failed`
(see the table above); recovery leaves them alone and the caller retries
them by calling `deliver_canonical` again (`failed -> pending`, attempt + 1).
`begin_delivery` refuses `pending`, `ambiguous` and `succeeded` rows with
`IllegalDeliveryTransition`, so an ambiguous row can never be re-posted
through `deliver_canonical` either.

The result is a `RecoveryReport` of `RecoveryItem`s (action `delivered`,
`review`, `unresolved` or `skipped`, a fixed-word reason, the remote id,
mismatched fields, and for `delivered` the resulting `DeliveryOutcome`).
Default log lines carry only labels and codes (`delivery.deliver status=ambiguous
attempt=1 posts=1`, `delivery.recover item action=delivered reason=found`,
`txn.lookup absent`). Canonical UUIDs, Sure ids, accounts, amounts and text
go to `log_sensitive()` only.

Residual risks: a person editing an entry's date by more than `window_days`
makes the lookup miss it, so the row stays `ambiguous` for review instead of
being confirmed. Rows that stay `unresolved` or `review` need an operator,
who must check Sure (including entries without our key) before deciding.
There is no UI for that yet.
