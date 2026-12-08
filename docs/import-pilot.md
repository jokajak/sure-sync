# Pilot: preview and import one account

The network-share worker has an opt-in path for a dedicated inbox and one
verified source-to-Sure account mapping. When enabled, it replaces the legacy
processor for that worker's `CONSUME_PATH`; other accounts' statements are not
imported. With no `SURE_SYNC_IMPORT_ROUTE`,
the existing OFX/QFX worker is unchanged. Do not point the pilot at a Sure
account previously imported through the legacy worker: old uploads have no
comparable durable import history. Use the read-only preview to check the
account and counts before submitting the first file. Verify the amount sign
convention against the source export. The
automated tests use synthetic statements and a fake Sure API.

1. Create the existing local account mapping and note its database ID and
   Sure account ID. Write a private route file outside the inbox. Copy the
   actual OFX identifiers exactly, including leading zeros:

   ```toml
   local_account_id = 1
   sure_account_id = "replace-with-sure-account-id"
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
   `DATABASE_URL` pointing at the initialized local database, run:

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
confirmed rows are skipped and the unsent rows can continue. If it reports
`sure_idempotency_unsupported:probe`, the worker could not confirm that Sure
supports the `source`/`external_id` contract (or another import was still
establishing it), so it stopped at the first refused row and sent nothing more; the file is
in `failed/needs-review`. Once Sure is confirmed to support it, re-drop that
exact file: no delivery was recorded, so every row is delivered. Do not manually reset
an ambiguous delivery until you have checked Sure.

## Upload from a saved account in the dashboard

With `SURE_SYNC_BROWSER_UPLOADS=true` on the dashboard and no
`SURE_SYNC_IMPORT_ROUTE`, open **Settings → Accounts** and choose **Upload**
beside the saved mapping. The upload page displays the Sure destination. Select
one OFX or QFX (up to 16 MiB), check the destination and counts, and confirm.
No TOML file, extra mapping, or laptop file drop is needed. The service matches
the exact statement account ID and the mapped bank ID for bank accounts.
Credit cards do not require a bank ID. Ambiguous mappings or mismatched
statements are rejected. Do not mix legacy file-drop and browser imports for
the same account; existing legacy history is rejected because it cannot be
safely deduplicated against browser imports.

This mode needs the dashboard and worker to run the same release and share
their database and server-side inbox. CSV browser uploads still require a
configured CSV profile and a dedicated route as described below.

## Upload with a dedicated route (including CSV)

For the same single-account pilot, enable `SURE_SYNC_BROWSER_UPLOADS=true`
on the **dashboard**. Both containers must use the same private
`SURE_SYNC_IMPORT_ROUTE` (and CSV profile if applicable), database and
`CONSUME_PATH` volume. Run both as the same user and update both together
when the route changes. If the worker has a different route (or no pilot
route), it leaves the browser upload untouched rather than importing it
under the wrong account. The volume is server-side only; no laptop mount is
needed. In the development Compose file, mount your private configuration
from the host, e.g. store it in `DATA_PATH` and point both containers at
`/app/data/route.toml`.

By default, browser uploads require both `DASHBOARD_USERNAME` and
`DASHBOARD_PASSWORD`. Use HTTPS for network access. On a trusted private
network, you may explicitly set `SURE_SYNC_ALLOW_UNAUTHENTICATED_UPLOADS=true`
on the dashboard and leave both credentials unset. Anyone who can reach the
dashboard can then submit statements; do not expose that deployment publicly.
Configured credentials still take precedence, and setting only one credential
still fails closed. In this mode, preview and confirm must use the same
dashboard process; after a restart, preview again.

The upload page uses only local assets and never sends the original filename
to the server.

Choose **Upload statement**, select one file (16 MiB maximum), review the
mapped account and counts, then choose **Submit for import**. Preview never
writes transactions or calls Sure. The server stages the bytes in a private
directory, confirms the preview still matches and moves the same file into
the worker's inbox. The confirmation expires after 15 minutes; abandoned
files are removed on the next upload. Queued means accepted by the worker's
inbox, not imported to Sure. The existing dashboard's processing stats and
the worker's archive/review handling still apply. Preview remains advisory:
the worker reconciles against current history when it processes the file.
