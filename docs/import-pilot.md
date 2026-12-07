# Pilot: preview and import one account

The network-share worker has an opt-in path for a dedicated inbox and one
verified source-to-Sure account mapping. When enabled, it replaces the legacy
processor for that worker's `CONSUME_PATH`; other accounts' statements are not
imported. With no `SURE_SYNC_IMPORT_ROUTE`,
the existing OFX/QFX worker is unchanged. Do not point the pilot at a Sure
account previously imported through the legacy worker: old uploads have no
comparable durable import history. Start with a disposable database and Sure
account. Check duplicates, account mapping, and signed amounts before any
real use.

1. Create the existing local account mapping and note its database ID and
   Sure account ID. Write a private route file outside the inbox. Copy the
   actual OFX identifiers exactly, including leading zeros:

   ```toml
   local_account_id = 1
   sure_account_id = "replace-with-disposable-sure-account-id"
   complete_ofx = false

   [ofx]
   account_kind = "bank"
   account_type = "CHECKING"
   bank_id = "123456780"
   account_id = "000001234"
   ```

   Include branch ID, account key, or institution organization/FID in the
   `[ofx]` table when those are part of the verified identity.

   Use one format per route: OFX and QFX are the same format. For CSV, replace
   the `[ofx]` table and `complete_ofx` with
   `csv_profile = "checking.csv-profile.toml"` (relative to your route file).
   Do not mix CSV and OFX exports for the same Sure account; their descriptions
   may differ and prevent duplicate matching. A CSV profile
   selects columns, not an account. Only submit files manually verified to
   belong to this inbox's account. For signed CSV, positive means money in;
   set `invert_amount = true` in the profile when the export is reversed.
   See [CSV profiles](csv-profiles/README.md). Leave `complete_ofx` false unless
   the operator has verified the source always exports complete posted ranges.
   CSV is conservatively treated as unknown coverage. The pilot accepts one
   statement/account and one currency per file; unsupported or ambiguous
   routing is rejected without sending anything.

2. From the checkout (or `/app` in the worker image), with `DATA_PATH` or
   `DATABASE_URL` pointing at the initialized test database, run:

   ```sh
   PYTHONPATH=. python worker/preview_import.py --route /path/route.toml /staging/test.qfx
   ```

   No Sure credentials are needed. It prints new, matched, and review counts.
   It does not record attempts, move the file, or send anything. A preview is
   not a reservation: if other files land meanwhile, preview again before
   moving yours into the inbox.

3. Set `SURE_SYNC_IMPORT_ROUTE=/path/route.toml` on the single worker. Copy a
   file to a temporary name **on the inbox volume**, then rename to its final
   `.csv`, `.ofx`, or `.qfx` name only when closed and complete. CSV has no
   end marker; never copy directly to a final filename. After staging,
   atomically rename the file into the inbox to apply it.

The worker archives successful files without overwriting an original. A file
with ambiguous matching or unconfirmed delivery goes under `failed/needs-review`;
unambiguous rows can still be delivered. Delivery intent is committed before
sending, so a restart or exact file replay cannot reset it. When a POST outcome
is uncertain, a matching read-back can confirm it; a miss does **not** authorize
another POST. The worker periodically rechecks that account. Files in review
remain there even if a later lookup confirms a delivery. If the worker reports
`sure_api_error:connection`, re-drop that exact file when Sure is reachable;
confirmed rows are skipped and the unsent rows can continue. Do not manually reset
an ambiguous delivery until you have checked Sure.
