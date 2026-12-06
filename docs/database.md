# Database configuration and upgrades

Without `DATABASE_URL`, the worker and dashboard continue to use SQLite at
`DATA_PATH/sure-sync.db`, defaulting to `/app/data/sure-sync.db` as before.
The Compose services share that mount. For a local run outside the container,
set `DATA_PATH` to a writable, absolute path. Use the same value for any worker
and dashboard processes sharing the database.

For PostgreSQL, install `requirements-postgres.txt` in addition to the base
requirements (or build the development Compose images with the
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

Pointing an existing installation at PostgreSQL does not transfer its
SQLite data. Keep the old file and perform any cross-engine migration as an
explicit separate task. Default upstream image tags may not include these
changes; build this fork's images before enabling the configuration.

## Regression tests

Run `python -m pytest -q tests/test_database_migrations.py`. Add
`SURE_SYNC_TEST_POSTGRES_URL` only when pointing at an empty, disposable test
database; the test creates persistent test tables and rows there. Never set
it to a deployed database. Delete the disposable database afterward.
