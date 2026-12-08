# Database configuration and upgrades

Without `DATABASE_URL`, the worker and dashboard continue to use SQLite at
`DATA_PATH/sure-sync.db`, defaulting to `/app/data/sure-sync.db` as before.
The Compose services share that mount. For a local run outside the container,
set `DATA_PATH` to a writable, absolute path. Use the same value for any worker
and dashboard processes sharing the database.

For PostgreSQL, install `requirements-postgres.lock` (the base requirements
plus the driver; see [dependencies.md](dependencies.md)) instead of
`requirements.lock` (or build the development Compose images with the
`INSTALL_POSTGRES=true` build argument). Use a dedicated database and
inject a URL through a secret or a protected environment file:

```text
DATABASE_URL=postgresql+psycopg://sure_sync:URL_ENCODED_PASSWORD@postgres.example/sure_sync?sslmode=verify-full
```

When connecting over the network, provision the CA and host name needed by
your PostgreSQL endpoint. Use a role limited to the Sure Sync database; the
automatic upgrader needs schema creation and migration privileges in its
target schema. Do not commit or print the real URL. A deployment can migrate
first with an appropriate role, but startup still takes a database migration
lock and checks the revision. Supply the same configuration to all services.
The state directory may still contain separate JSON dashboard statistics; this
change does not move those statistics into PostgreSQL.

## SQLite Compose upgrade preflight

**Before running `docker compose up`, `down`, or replacing either existing
container**, identify where each old service actually kept its database.
Older Compose configurations could pass the host's `DATA_PATH` from `.env`
into the container while still mounting that host directory at `/app/data`.
If the old in-container path was somewhere else, its database may live in a
container's writable layer. Recreating or removing that container can
destroy that copy. An existing but empty database on the mount is not
evidence that there was no prior database.

1. Identify the old worker and dashboard containers (`docker compose ps -a`
   or `docker ps -a`). For **each** existing container, inspect its effective
   `DATA_PATH`, working directory and mounts; do not dump the whole environment:

   ```sh
   docker inspect --format '{{range .Config.Env}}{{if eq (index (split . "=") 0) "DATA_PATH"}}{{println .}}{{end}}{{end}}' CONTAINER
   docker inspect --format '{{.Config.WorkingDir}}{{range .Mounts}}{{println}}{{.Source}} -> {{.Destination}}{{end}}' CONTAINER
   ```

   If `DATA_PATH` is absent, use `/app/data`. For relative paths, resolve
   against that container's working directory (normally `/app`). Check
   `sure-sync.db` at that resolved path and at the mounted `/app/data` in
   both services. Identical container path strings do not imply the same
   backing file. Note whether a location is a mount shared by both services
   or belongs to a single container's writable layer.
2. Stop **both** services without removing them. Keep the old containers
   stopped and intact while making and checking backups. Use an unsynced,
   access-restricted host backup directory outside the source checkout;
   keep separate copies for each candidate path. For files in the container
   layer, use `docker cp CONTAINER:/actual/path/sure-sync.db PRIVATE_BACKUP_DIR/`
   and copy any adjacent `sure-sync.db-wal`, `sure-sync.db-shm` or
   `sure-sync.db-journal` into the same candidate directory. For a mounted
   location, copy from the corresponding host directory while the services
   are stopped. Preserve the original source files and optional
   `stats.json` separately; do not start the services just to inspect them.
3. On each **copy**, use SQLite's backup command to make a standalone
   database in a separate new file. Verify it with `PRAGMA integrity_check`
   (expect `ok`) and compare expected mappings, sync history, and
   transaction-log counts. Do not choose a copy by timestamp alone. If
   worker/web used different writable-layer files, the mounted file is
   empty, or multiple candidates hold differing data, keep every backup
   and decide explicitly which is authoritative before proceeding.
4. For Compose, the new default destination is `sure-sync.db` in the host
   directory bound to `/app/data`. If the verified database is already
   there, keep it in place. If that destination does not exist, place the
   verified standalone backup there with the service's required ownership
   and access restrictions. **Never overwrite a different existing database
   or leave its sidecar files next to a replacement.** For conflicting copies,
   reconcile on separate files or configure a different shared destination
   explicitly. Restart/recreate services only when the selected file and
   independently verified backup are in place.

## Applying migrations

Before upgrading an existing installation, stop both services and back up
the database separately from any statement intake. For SQLite, back up the
correct database with SQLite's backup command; for PostgreSQL, take a
`pg_dump` or a consistent managed backup. Treat both as sensitive. Run
`python -m core.db` with the intended environment or let a service start
and upgrade automatically. The baseline creates tables for an empty
database and adopts matching pre-Alembic tables without changing rows.
If the schema does not match, startup fails rather than dropping or stamping
tables blindly. Correct the schema on a copy first. Roll back by restoring a
verified backup, not by dropping the baseline tables.

### Upgrading: amount migration

Revision `0002_exact_transaction_amount` converts the transaction log's
`amount` column from a float (SQLite `REAL`, PostgreSQL `double precision`)
to exact fixed-point text such as `12.34`.

- **What it preserves.** Each legacy value is rendered as the shortest
  plain decimal that converts back to exactly the same double, so
  `float(new_text) == old_value` for every row and two distinct legacy
  values never become identical. An amount that was a short decimal comes
  back unchanged (`12.34`); a double that only approximates a decimal, such
  as the sum `0.1 + 0.2`, keeps its full form (`0.30000000000000004`)
  rather than being rounded onto a neighbouring value.
- **What it cannot recover.** Decimal digits the old `REAL` storage already
  lost are gone: trailing zeros (`5.10` was stored as `5.1`) and any digits
  beyond what a double holds. Review such rows by hand if they matter.
- **Preflight.** Before changing the schema, the migration checks that every
  converted value round-trips to its stored double and stops otherwise. The
  error names only the affected transaction row ids, never amounts. The
  written text is checked again after the column change.

Recovery path: back up the database file (or take a `pg_dump`) before
upgrading, as described above. If the upgrade stops with an amount
migration error, keep the services stopped, restore the backup (a preflight
failure leaves the schema unchanged, but restoring is the safe default),
and report the row ids from the error message. Do not edit amounts in the
live database to get past the check. The downgrade converts the text back
to a float; it restores the original double for rows written by the
upgrade and is only meant for rolling back a release.

Pointing an existing installation at PostgreSQL does not transfer its
SQLite data. Keep the old file and perform any cross-engine migration as an
explicit separate task. Default upstream image tags may not include these
changes; build this fork's images before enabling the configuration.

## Provenance schema (0003)

Revision `0003_import_provenance` (#5) adds four tables and changes no
existing table or row. Models are in `core/models/provenance.py`; the only
code that reads or writes them is `core/services/provenance.py`.

| Table | One row per | Key columns |
| --- | --- | --- |
| `statement_import` | statement for one mapped account from one file | `account_id` (FK `account`), `file_sha256`, `source_format`, `profile_name`/`profile_version`, `currency`, `coverage_start`/`coverage_end`/`coverage_complete`, `outcome`, `error_code`, `attempt_count`, `evidence_generation` |
| `import_observation` | statement row in an import | `import_id`, `row_index`, `row_key`, `posted_on`, `amount` (exact text), `currency`, `description_key`, `stable_ref`, `source_metadata`, `outcome`, `reason`, `canonical_id`, `candidate_ids` |
| `canonical_transaction` | real transaction | `canonical_id` (uuid4 text, primary key), `account_id`, the fingerprint fields, `stable_ref`, `first_import_id` |
| `delivery` | canonical transaction sent (or being sent) to Sure | `canonical_id`, `sure_account_id`, `state`, `external_id` (= `canonical_id`), `remote_id`, `attempts`, `last_error_code` |

All timestamps are naive UTC (`core.helpers.clock.utc_now`) in
`DateTime(timezone=False)` columns. Amounts are signed fixed-point text, as in
`transaction.amount`.

**Identity.** An import is identified by `(account_id, file_sha256)`, the
SHA-256 of the file bytes. Filenames and paths are never stored. A canonical
UUID is generated client-side, never derived from content, never updated, and
becomes Sure's `external_id` once delivery is wired (#7). The planner's
`Fingerprint.account` for a local account is `str(account.id)`
(`provenance.account_key`). The legacy `transaction` log is preserved as is
and is never read as identity: it carries float-derived amounts and no FITID.

**Import idempotency.** `record_import` returns the existing row for the same
bytes and account (`created=False`) and increments `attempt_count`; it never
adds a second row. A `succeeded`/`partial` import is otherwise left
unchanged, and different metadata for it raises `ImportConflictError`. A
`pending` or `failed` import holds no observations, so its metadata is
refreshed and a failed one returns to `pending`. If that changes any planning
evidence (source format, profile, currency or coverage), `evidence_generation`
is incremented.

Every change to an existing import (refresh, reopen, attempt count,
`fail_import`, `apply_plan`'s claim) is a single database-side
`UPDATE ... WHERE outcome = <read> AND evidence_generation = <read>`, with
counters incremented in SQL. A refresh that loses that race writes nothing,
re-reads the row and recomputes; it never reuses a generation for different
evidence and never reopens an import completed after it was read. This does
not depend on row locks, which SQLite does not have. `fail_import` accepts an
optional `evidence_generation` so a failure found under old evidence cannot
fail a refreshed import.

**Stale plans.** A plan is valid only for the inputs it was computed from.
Read them with `planning_inputs(engine, import_id)` (coverage, canonical
history, `evidence_generation`, `history_count`) and pass the generation and
count back to `apply_plan`. In the same transaction that writes, and before
any write, `apply_plan`:

- locks the account row (PostgreSQL; SQLite already has a single writer), so
  applies for one account are serialized;
- claims the import with a compare-and-set on
  `(id, outcome = pending, evidence_generation)`;
- recounts the account's canonicals (in the import's currency, when it
  declares one) and compares the count with `history_count`. Canonicals are
  never updated or deleted, so the count identifies the history exactly;
  linking a MATCH adds no canonical and does not change planner input.

A mismatch raises `StalePlanError` and changes nothing; read the inputs
again, plan again and apply the new plan. Example: a plan made under complete
coverage gives MATCH; the same bytes are re-recorded with coverage revoked;
the old plan is refused, and a new plan gives REVIEW.

If another caller completed the import under the same evidence generation,
`apply_plan` raises `ImportCompletedConcurrentlyError` (a typed
`ImportConflictError`) without writing. `reconcile_local_import` catches it
and returns the persisted result after checking that the rows match. Changed
evidence still raises `StalePlanError`, even if the other caller completed the
import. A failed import is not replayed as completed.

**Import outcome.**

```text
pending --apply_plan--> succeeded   (every row NEW or MATCH)
pending --apply_plan--> partial     (at least one row REVIEW)
pending --fail_import-> failed      (fixed ImportErrorCode)
failed  --record_import--> pending  (same bytes, retried)
```

`apply_plan` stores every observation and the #40 `Decision` (outcome and
reason) in one transaction: NEW rows get a new canonical, MATCH rows are
linked to an existing canonical, REVIEW rows stay unlinked and keep their
candidate IDs. Before writing, every MATCH target and every REVIEW candidate
must exist, belong to the import's account and have the row's currency, and
every row's currency must equal the import's currency when it declares one;
otherwise `OutOfScopeError` is raised. The planner keys stable references by
account and currency (#77), and `planning_inputs` also limits history to the
import's currency when it declares one (#36: compare references only within
one account and currency). An import without a declared currency (for example
a multi-currency CSV) gets the whole account's history, and a reference reused
across currencies plans as NEW in each currency. On any error nothing is written and the import stays `pending`. The database allows at most one observation per
canonical transaction per import (`UNIQUE (import_id, canonical_id)`; rows in
review hold NULL, which never conflicts), and a review row can never hold a
link.

`source_metadata` keeps only `statement_number`, `row_number`,
`source_line`, `fitid_status` and `user_on`. Raw payee and memo text,
account and institution identifiers, balances and file names from #36's
`source` object are dropped. The `description_key` and `stable_ref` (FITID)
needed for matching are stored, so treat the database as sensitive, as
before.

**Delivery state machine.** Delivery is separate from reconciliation:

```text
(none)    --begin_delivery-->  pending       (committed before any network call)
failed    --begin_delivery-->  pending       (retry, attempts + 1)
pending   --mark_delivered-->  succeeded     (terminal; remote_id required)
pending   --mark_failed----->  failed        (fixed DeliveryErrorCode)
pending   --mark_ambiguous-->  ambiguous     (the request may have reached Sure)
ambiguous --mark_delivered-->  succeeded     (lookup by external_id found it)
ambiguous --mark_failed----->  failed        (lookup showed it is absent)
```

Each transition is a compare-and-set on `(state, attempts)`. Any other
transition, or a stale attempt number, raises `IllegalDeliveryTransition`.
There is one delivery per canonical transaction, and its Sure account is
fixed at the first attempt. Re-mapping a local account to another Sure
account therefore cannot silently re-deliver its history. After a crash, a
`pending` row (`deliveries_in_state(engine, "pending")`) means a request may
have been sent. Recover by marking it `ambiguous` and resolving it with a
lookup, never by posting again blindly.

`mark_ambiguous` takes an optional fixed code. `core.services.delivery` uses
`review_required` for a Sure answer that did not match the request. Recovery
never re-sends an `ambiguous` row (it only confirms one by lookup), and
`begin_delivery` refuses it, so only `failed` rows are retried. Without a
code, it clears any code left by an earlier failed attempt.
`core.services.delivery` (`deliver_canonical`, `recover_deliveries`) drives this state machine against Sure; see
[Durable delivery](sure-delivery.md#durable-delivery). Two codes were added
for it, `idempotency_unsupported` and `review_required`. `last_error_code`
is a plain `String(32)` with no check constraint, so this needs no migration.

**Not yet wired.** The worker, dashboard and CLI do not use these tables, and
live ingestion is unchanged. Still to come: worker integration (record
imports, plan from `planning_inputs`, `apply_plan`), calling
`core.services.delivery` (#7) from the worker, a bootstrap pass for transactions that earlier releases
already sent to Sure without an `external_id`, and review resolution for
`partial` imports. Downgrading to `0002` drops the four tables and the
provenance in them.

## Regression tests

Run `python -m pytest -q tests/test_database_migrations.py
tests/test_provenance.py tests/test_durable_delivery.py`. Add
`SURE_SYNC_TEST_POSTGRES_URL` only when pointing at an empty, disposable test
database; the test creates persistent test tables and rows there. Never set
it to a deployed database. Delete the disposable database afterward.

## Transaction log pages and retention

The dashboard displays a bounded, newest-first page of upload attempts. Its
status filter applies across the log, not just to rows already visible.
Use **Older uploads** for the next page and **Newest / refresh** to go back
and see recent uploads. Paging does not change or delete any records.

`GET /api/transactions` still returns a JSON array with exact amounts as
strings, now limited to 50 rows by default. Use `limit=1..200`; the existing
`start_date` (exclusive) and `end_date` (inclusive) filter UTC upload
timestamps rather than statement dates. `status` accepts `all`, `success`,
`failed`, or `duplicate`; `order` accepts `oldest` (the existing default)
or `newest`. Rows with the same timestamp are ordered by ID. When the
response has an `X-Next-Cursor` header, pass its opaque value as the next
request's `cursor` (URL-encoded) with the same dates, status and order.
An absent header means the last page. This is not a snapshot across requests;
start again without a cursor to see new records ahead of earlier pages.

No automatic retention or pruning is enabled. Keep that default until an
owner approves a policy and the import provenance design (#5) distinguishes
authoritative records from disposable dashboard logs. Pagination bounds
rows returned, not database size or scan cost; consider measuring a
timestamp-plus-ID index (including SQLite legacy timestamp normalization)
after the provenance migration lands.

## Delivery result (0004)

Revision `0004_import_delivery_result` adds one nullable column,
`statement_import.delivery_error_code` (`String(64)`). After each run the
worker writes the fixed delivery-phase code there (for example
`sure_idempotency_unsupported:probe` or `sure_api_error:connection`); `NULL`
means no delivery problem. `outcome` still describes local reconciliation
only (`pending`/`succeeded`/`partial`/`failed`) and is never changed by
delivery. The dashboard's Recent imports card (`core.services.import_history`)
shows `delivery_error_code` if set, otherwise the import's own `error_code`.

### Shared local reconciliation entry point

`core.services.local_reconciliation.reconcile_local_import(engine, evidence,
observations)` records, plans and persists one already-normalized statement.
A caller must verify the mapped local account, the original byte digest, and
the normalization profile/version. Only assert complete coverage when the
export is verified complete for its declared currency and interval. Dates
alone never enable content-based occurrence matching. An import without a
declared currency can contain multiple currencies, but cannot assert complete
coverage through this entry point.

Results distinguish local success/partial review from an exact completed
replay and report each row's outcome, reason, link or unlinked candidates.
`created_canonical_ids` contains only IDs created by the invocation. The
planner's unconfirmed IDs are returned on a fresh plan; replay does not run
the planner and reports those IDs as unavailable (`None`). Unconfirmed IDs
never imply deletion. Replay requires matching import evidence and ordered
normalized rows; a conflicting interpretation is rejected, not rewritten.
The import identity remains account-scoped, so the caller must independently
verify a different account mapping and never treat digest equality alone as
permission to remap an import.

If evidence or canonical history changes while planning, this service
propagates the conflict and writes no observations from the stale plan.
A newly registered import may remain pending. The caller should reverify
inputs before retrying. This is local only: it neither calls Sure nor records
delivery intent; neither a success nor an exact replay proves remote delivery.
The CLI, worker, parsing, and delivery integration are separate.
