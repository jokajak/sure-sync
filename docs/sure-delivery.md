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
- The response renders the transaction at the top level (`show.json.jbuilder`)
  and includes `id`, `external_id`, `source` and `amount_decimal`.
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

The list exposing the fields is necessary but not sufficient: a server could
expose them without accepting them on create. So every create response must
also **echo** the `external_id` and `source` that were sent. A mismatch is a
hard failure (`sure_idempotency_unsupported`). It is never retried and it
revokes the cached verdict. The entry that response created may be a
duplicate, so its `remote_id` is returned for review. Writing a probe entry
was rejected as an alternative because it would leave data in the user's
books.

## Results

`create_idempotent(transaction, external_id)` sends one request and returns a
`CreationResult`:

| status      | meaning                                                         |
|-------------|-----------------------------------------------------------------|
| `created`   | 201: a new entry was created; `remote_id` is set                |
| `existing`  | 200: Sure already had this key; `is_duplicate=True`, `remote_id` set |
| `ambiguous` | timeout, connection error, 5xx or an unreadable 2xx; may or may not be applied |
| `failed`    | definitely not applied, or the echo did not match; see `code`   |

If the probe has not confirmed support, nothing is sent and the call returns
`failed` with `code = sure_idempotency_unsupported:probe`. Local validation
failures (a missing field, an unsupported amount, a blank `external_id`)
return `invalid_transaction`.

## Retry rules

`deliver_with_retry(transaction, external_id, attempts=3, backoff=1.0,
max_retry_after=60)` returns a `DeliveryResult` whose `state` is `created`,
`existing`, `ambiguous` or `failed:<code>`. `<code>` comes from the closed
grammar in `core/helpers/errors.py`; `is_safe_delivery_state` validates it.

- It runs only after the probe has confirmed support, and it resends exactly
  the same `external_id` every time. That is what makes re-sending safe.
- It retries timeouts, connection errors, 5xx, 429 and unreadable 2xx
  responses. The delay doubles from `backoff`, or `backoff` can be a callable.
- A 429 or 503 `Retry-After` header is honoured, as seconds or an HTTP date,
  up to `max_retry_after`. A longer wait ends the delivery instead of
  sleeping.
- It never retries a 4xx other than 429, an echo mismatch or a local
  validation failure.
- If the last attempt was ambiguous, the result is `ambiguous`. If it was a
  429 after an earlier ambiguous attempt, the result is also `ambiguous`. A
  4xx after an ambiguous attempt is a definite failure, because Sure looks the
  key up before validating, so a committed earlier attempt would have
  returned 200.
- `sleep` and `clock` are injectable on the `TransactionsClient` constructor.
  `sleep` can also be passed per call.

Default log lines carry fixed event codes only, for example
`txn.probe idempotency=supported reason=ok`, `txn.deliver created attempt=1`,
`txn.deliver retry attempt=2 reason=timeout`,
`txn.deliver failed code=sure_api_error:422 attempts=1` and
`txn.deliver refused code=sure_idempotency_unsupported:probe`. The payee,
amount, account, `external_id`, response bodies and URLs go to
`log_sensitive()` only.

## Caveats for the caller (#5)

- **Remote deletion.** If a user deletes the entry in Sure, a later request
  with the same key creates it again. The caller must not re-deliver a row
  already marked delivered. Retries are for resolving a pending or ambiguous
  row, not for re-syncing.
- **Per-account scope.** The key is unique per Sure account. Changing an
  account mapping and delivering again creates a new entry in the new
  account.
- **No content comparison.** A 200 returns whatever entry holds the key, even
  if someone has since renamed or edited it in Sure. The client does not
  compare fields.
- **Legacy rows.** Transactions created by earlier sure-sync releases have no
  `external_id`, so this contract cannot deduplicate them. Bootstrapping them
  belongs to #5 and #6. Until then the worker keeps the content-based
  `exists()` check.
- **Older servers.** On a server without the contract, `create_idempotent` and
  `deliver_with_retry` refuse to send anything. Callers should fall back to
  the legacy path or stop.
