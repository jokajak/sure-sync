# Security & local data handling

Sure Sync processes raw bank statements and holds an API key with read/write
access to your Sure instance. This page describes how that data is protected
by default and what you should do as an operator.

## Container images

The protections described on this page exist only in code built from **this
repository**. The published upstream images referenced in
`docker-compose.yml` and the README (`ghcr.io/shrestha-bishal/sure-sync-worker`,
`ghcr.io/shrestha-bishal/sure-sync-web`, `ghcr.io/shrestha-bishal/sure-sync`)
do **not** include them: with those images, logs contain payees, amounts and
raw API replies, the dashboard shows raw error text, there is no dashboard
authentication, and files are created with default permissions.

Until this fork publishes its own images, build locally:

```bash
docker compose -f docker-compose.dev.yml up -d --build
```

(or `docker build --target worker-stage -t sure-sync-worker .` and
`--target web-stage` for the web image, then point `docker-compose.yml` at
them).

## Network calls

The worker and the dashboard make **no third-party network calls**. The only
outbound HTTP traffic is to the Sure API configured in `API_URL`. Nothing is
sent to telemetry, analytics or update services.

## Secrets (`.env`)

- All secrets (`API_KEY`, `DASHBOARD_PASSWORD`) are read from environment
  variables, normally via the `.env` file next to `docker-compose.yml`.
- Restrict the file to your user and never commit it (it is in `.gitignore`):

  ```bash
  chmod 600 .env
  ```

- Use a dedicated Sure API key for Sure Sync so it can be revoked on its own.
- The configured `API_KEY` value (and any `X-Api-Key: ...` header value) is
  always scrubbed from log output.

## Dashboard authentication and binding

- `docker-compose.yml` publishes the dashboard on **`127.0.0.1:9000` only**,
  so it is reachable from the Docker host but not from your network.
- Set both variables in `.env` to enable HTTP Basic authentication for every
  route (pages, `/api/*` and `/static`):

  ```env
  DASHBOARD_USERNAME=admin
  DASHBOARD_PASSWORD=<long random password>
  ```

  If neither is set the dashboard is unauthenticated (backwards compatible)
  and a warning is logged at startup. If only one is set, all requests are
  rejected with `503` until the configuration is fixed.
- To expose the dashboard deliberately (e.g. on your LAN), enable
  authentication first, then change the port mapping, for example
  `"9000:8000"` or `"192.168.1.10:9000:8000"`. Basic auth sends credentials
  on every request, so put it behind a TLS-terminating reverse proxy (Caddy,
  Traefik, nginx) or a VPN rather than exposing plain HTTP. Anyone with
  dashboard access can create, edit and delete account mappings.

## Log redaction

By default the worker logs **event codes and counts**, not transaction data:

```text
txn.create ok account=••••1a2b
txn.duplicate account=••••1a2b
file.processed transactions=12 created=11 duplicates=1 rejected=0
file.failed file=statement.ofx error=sure_api_error:422
```

Payees, amounts, dates of individual transactions and raw Sure API replies
are never written by default. In addition, every message written through the
shared `log()` helper is redacted:

- digit runs of 6 or more (account / routing numbers) are masked to the last 4
  digits, e.g. `123456789` -> `••••6789`; dates (`2026-01-05`) are left intact;
- URL query strings are removed (`...transactions?[REDACTED]`), because Sure
  API errors include payees, amounts and dates in the query string;
- the API key is always removed.

Account mapping keys and Sure account ids are logged masked.

### `LOG_SENSITIVE`

Set `LOG_SENSITIVE=true` to additionally log `[SENSITIVE]` lines with the
transaction details (payee, amount, date, raw API reply) and full exception
text. These lines still go through the redaction above (account numbers
masked, URL query strings and the API key removed). Only enable this
temporarily for debugging, and treat such logs as sensitive.

> Note for contributors: never log transaction details or exception text with
> `log()`; use `log_sensitive()`.

## Dashboard error stats (`stats.json`, `/api/stats`)

`stats.json` is served by the dashboard, so the worker stores only a safe
error **category** for the last failure, never exception text:

| `last_error` | Meaning |
|---|---|
| `unsupported_file: no transactions found` | File parsed but contained no transactions |
| `unmapped_account: account ••••0001:••••1234 is not mapped` | No mapping for the statement's account (masked) |
| `parse_error` | The statement could not be parsed |
| `sure_api_error:<HTTP status>` (or `:timeout`, `:connection`) | The Sure API rejected or failed a request |
| `internal_error` | Anything else; see the worker log (with `LOG_SENSITIVE=true` for details) |
| `archive_error:unavailable` | Archive destination failed its preflight; nothing was sent to Sure, the input stays in the inbox |
| `archive_error:not_removed` | Archiving failed; the input was left in place |
| `legacy_error` | Any other value (e.g. free text written by an older release), hidden |

`last_error` must fully match this closed grammar, both when it is written and
when `stats.json` is loaded; a known category followed by free text (e.g.
`parse_error: <payee> paid <amount>`) is shown as `legacy_error`.

The file name itself is never stored, because bank download names often
contain people's names, dates, amounts and account numbers. `last_file` is a
label of the form `<format>#<id>` (e.g. `ofx#3f9a-2c1b`): the format is one of
`ofx`, `qfx`, `qbo`, `csv` or `file`, and the ID is the first 8 hex digits
(in two groups of 4, so log redaction never masks it) of an HMAC-SHA256 of the
name under a random key generated at worker start, so it is stable within a
run but cannot be reversed. Any other value loaded from an older `stats.json`
is shown as `legacy_file`.

Default worker logs use the same label with fixed event codes
(`file.processing`, `file.parsed`, `file.processed`, `file.failed`,
`file.archived`, `file.archive_failed`, `account.unmapped`), so a log line can be matched to the
dashboard. File names and archive paths, which contain bank/account names
and dates, are only logged with `LOG_SENSITIVE=true`.

## Archive paths

Processed and failed statements are archived under
`<CONSUME_PATH>/{processed,failed}/<bank name>/<account name>/<year>/<month>/`.
Bank and account names come from the account mapping (editable through the
dashboard API), so they are sanitised into a single path component: `/`, `\`
and NUL become `_`, control characters are dropped, and empty, `.` or `..`
names become `unknown`. Archives can never be written outside the
`processed`/`failed` directories.

## Container user and file permissions

- Both containers run as a **non-root** user, `${PUID:-1000}:${PGID:-1000}`.
  Set `PUID`/`PGID` in `.env` to your host user (`id -u`, `id -g`) and make
  sure the host directories are owned by it:

  ```bash
  sudo chown -R "$(id -u):$(id -g)" "$CONSUME_PATH" "$DATA_PATH"
  ```

  Older releases ran the worker as root (`0:0`), so existing directories may
  be root-owned and need the `chown` above after upgrading.
- The worker and the dashboard set a `077` umask at startup, so everything
  they create (the SQLite database `sure-sync.db`, `stats.json`, archive
  directories) is readable only by that user. `stats.json` is written with
  mode `0600`. Override with `UMASK` (octal, e.g. `027`) if you need group
  read access.
- The worker and dashboard must run with the same uid so both can access
  the files in `DATA_PATH`.

## Backups

`DATA_PATH` contains the SQLite database (`sure-sync.db`, account mappings and
sync history) and `stats.json`.

- Simplest: stop the stack, copy the directory, start again:

  ```bash
  docker compose stop
  cp -a "$DATA_PATH" "/secure/backups/sure-sync-$(date +%F)"
  docker compose start
  ```

- Online: use SQLite's backup command, which is safe while running:

  ```bash
  sqlite3 "$DATA_PATH/sure-sync.db" ".backup '/secure/backups/sure-sync.db'"
  ```

Store backups with the same restrictive permissions (and ideally encrypted),
as they reveal account identifiers and transaction history.

## Retention and deletion of statements

`CONSUME_PATH/processed/` and `CONSUME_PATH/failed/` hold the **original bank
statements** (full account numbers, payees and amounts), organised as
`bank/account/year/month`. Sure Sync never deletes them.

- Decide on a retention period and remove old archives once the data is in
  Sure, e.g. to delete statements older than a year:

  ```bash
  find "$CONSUME_PATH/processed" -type f -mtime +365 -print -delete
  ```

- Review `failed/` regularly; files there were not imported.
- `rm` does not securely erase data on most filesystems (especially SSDs and
  copy-on-write filesystems). For stronger guarantees keep `CONSUME_PATH` and
  `DATA_PATH` on an encrypted volume, and remember that backups/snapshots
  keep copies of deleted files.
