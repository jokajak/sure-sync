"""Adopt the pre-Alembic schema without rewriting account or transaction rows."""

import sqlalchemy as sa
from alembic import op
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None


def _baseline_schema() -> sa.MetaData:
    schema = sa.MetaData()
    sa.Table(
        "account",
        schema,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("sure_account_id", sa.String, nullable=False),
        sa.Column("bank_name", sa.String, nullable=False),
        sa.Column("account_id", sa.String, nullable=False),
        sa.Column("account_name", sa.String, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("updated_at", sa.DateTime, nullable=False),
        sa.Column("bank_id", sa.String),
        sa.Column("notes", sa.String),
    )
    sa.Table(
        "accountsync",
        schema,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("account_id", sa.Integer, nullable=False),
        sa.Column("last_synced_at", sa.DateTime, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    sa.Table(
        "transaction",
        schema,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("account_id", sa.Integer, nullable=False),
        sa.Column("date", sa.String, nullable=False),
        sa.Column("description", sa.String, nullable=False),
        sa.Column("amount", sa.Float, nullable=False),
        sa.Column("currency", sa.String, nullable=False),
        sa.Column("nature", sa.String, nullable=False),
        sa.Column("is_successful", sa.Boolean, nullable=False),
        sa.Column("is_duplicate", sa.Boolean, nullable=False),
        sa.Column("message", sa.String),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    return schema


def upgrade() -> None:
    connection = op.get_bind()
    schema = _baseline_schema()
    inspector = sa.inspect(connection)
    present = {name for name in schema.tables if inspector.has_table(name)}
    if not present:
        schema.create_all(connection, checkfirst=False)
        return

    def fail() -> None:
        raise RuntimeError(
            "Existing Sure Sync tables do not match the baseline schema; "
            "back up the database and reconcile the legacy schema before upgrading."
        )

    if present != set(schema.tables):
        fail()

    for table in present:
        if inspector.get_pk_constraint(table)["constrained_columns"] != ["id"]:
            fail()

    migration_context = MigrationContext.configure(
        connection=connection,
        opts={
            "include_name": lambda name, type_, _parent: (
                type_ != "table" or name in schema.tables
            ),
            "compare_server_default": True,
        },
    )
    if compare_metadata(migration_context, schema):
        fail()


def downgrade() -> None:
    raise RuntimeError("Baseline downgrade would delete local data; restore a backup.")
