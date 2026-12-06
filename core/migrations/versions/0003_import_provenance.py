"""Add import provenance, canonical transaction identity and delivery state.

Creates four new tables and changes no existing table or row:

* ``statement_import``: one statement for one mapped account from one file,
  keyed by the SHA-256 of the file bytes (never a filename or path).
* ``canonical_transaction``: immutable client-generated UUIDs.
* ``import_observation``: one row per statement row with the reconciliation
  outcome; at most one observation per canonical transaction per import.
* ``delivery``: delivery state, separate from reconciliation.

The legacy ``transaction`` log is not read, copied or used as identity.
Downgrade drops the four tables (and the provenance recorded in them).
"""

import sqlalchemy as sa
from alembic import op

revision = "0003_import_provenance"
down_revision = "0002_exact_transaction_amount"
branch_labels = None
depends_on = None

IMPORT_OUTCOMES = ("pending", "succeeded", "partial", "failed")
OBSERVATION_OUTCOMES = ("new", "match", "review")
DELIVERY_STATES = ("pending", "succeeded", "failed", "ambiguous")


def _in(column, values):
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _timestamp(name, nullable=False):
    return sa.Column(name, sa.DateTime(timezone=False), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "statement_import",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "account_id",
            sa.Integer,
            sa.ForeignKey("account.id", name="fk_statement_import_account"),
            nullable=False,
        ),
        sa.Column("file_sha256", sa.String(64), nullable=False),
        sa.Column("source_format", sa.String(16), nullable=False),
        sa.Column("profile_name", sa.String(64)),
        sa.Column("profile_version", sa.Integer),
        sa.Column("currency", sa.String(3)),
        sa.Column("coverage_start", sa.Date),
        sa.Column("coverage_end", sa.Date),
        sa.Column("coverage_complete", sa.Boolean, nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("error_code", sa.String(32)),
        sa.Column("attempt_count", sa.Integer, nullable=False),
        sa.Column(
            "evidence_generation", sa.Integer, nullable=False, server_default="1"
        ),
        _timestamp("created_at"),
        _timestamp("updated_at"),
        _timestamp("completed_at", nullable=True),
        sa.UniqueConstraint(
            "account_id", "file_sha256", name="uq_statement_import_account_file"
        ),
        sa.CheckConstraint(
            _in("outcome", IMPORT_OUTCOMES), name="ck_statement_import_outcome"
        ),
        sa.CheckConstraint(
            "length(file_sha256) = 64", name="ck_statement_import_sha256_length"
        ),
        sa.CheckConstraint(
            "NOT coverage_complete OR "
            "(coverage_start IS NOT NULL AND coverage_end IS NOT NULL)",
            name="ck_statement_import_complete_has_dates",
        ),
        sa.CheckConstraint(
            "coverage_start IS NULL OR coverage_end IS NULL "
            "OR coverage_start <= coverage_end",
            name="ck_statement_import_coverage_order",
        ),
        sa.CheckConstraint("attempt_count >= 1", name="ck_statement_import_attempts"),
        sa.CheckConstraint(
            "evidence_generation >= 1",
            name="ck_statement_import_evidence_generation",
        ),
    )

    op.create_table(
        "canonical_transaction",
        sa.Column("canonical_id", sa.String(36), primary_key=True),
        sa.Column(
            "account_id",
            sa.Integer,
            sa.ForeignKey("account.id", name="fk_canonical_transaction_account"),
            nullable=False,
        ),
        sa.Column("posted_on", sa.Date, nullable=False),
        sa.Column("amount", sa.String, nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("description_key", sa.String, nullable=False),
        sa.Column("stable_ref", sa.String),
        sa.Column(
            "first_import_id",
            sa.Integer,
            sa.ForeignKey(
                "statement_import.id", name="fk_canonical_transaction_first_import"
            ),
        ),
        _timestamp("created_at"),
        sa.CheckConstraint(
            "length(canonical_id) = 36", name="ck_canonical_transaction_uuid_length"
        ),
    )
    op.create_index(
        "ix_canonical_transaction_account", "canonical_transaction", ["account_id"]
    )
    op.create_index(
        "ix_canonical_transaction_account_ref",
        "canonical_transaction",
        ["account_id", "stable_ref"],
    )

    op.create_table(
        "import_observation",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "import_id",
            sa.Integer,
            sa.ForeignKey("statement_import.id", name="fk_import_observation_import"),
            nullable=False,
        ),
        sa.Column("row_index", sa.Integer, nullable=False),
        sa.Column("row_key", sa.String, nullable=False),
        sa.Column("posted_on", sa.Date, nullable=False),
        sa.Column("amount", sa.String, nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("description_key", sa.String, nullable=False),
        sa.Column("stable_ref", sa.String),
        sa.Column("source_metadata", sa.JSON),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(32), nullable=False),
        sa.Column(
            "canonical_id",
            sa.String(36),
            sa.ForeignKey(
                "canonical_transaction.canonical_id",
                name="fk_import_observation_canonical",
            ),
        ),
        sa.Column("candidate_ids", sa.JSON),
        _timestamp("created_at"),
        sa.UniqueConstraint(
            "import_id", "row_index", name="uq_import_observation_row_index"
        ),
        sa.UniqueConstraint(
            "import_id", "row_key", name="uq_import_observation_row_key"
        ),
        sa.UniqueConstraint(
            "import_id", "canonical_id", name="uq_import_observation_canonical"
        ),
        sa.CheckConstraint(
            _in("outcome", OBSERVATION_OUTCOMES), name="ck_import_observation_outcome"
        ),
        sa.CheckConstraint(
            "(outcome = 'review' AND canonical_id IS NULL) OR "
            "(outcome <> 'review' AND canonical_id IS NOT NULL)",
            name="ck_import_observation_link",
        ),
    )
    op.create_index(
        "ix_import_observation_canonical", "import_observation", ["canonical_id"]
    )

    op.create_table(
        "delivery",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "canonical_id",
            sa.String(36),
            sa.ForeignKey(
                "canonical_transaction.canonical_id", name="fk_delivery_canonical"
            ),
            nullable=False,
        ),
        sa.Column("sure_account_id", sa.String, nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("external_id", sa.String(36), nullable=False),
        sa.Column("remote_id", sa.String),
        sa.Column("attempts", sa.Integer, nullable=False),
        sa.Column("last_error_code", sa.String(32)),
        _timestamp("created_at"),
        _timestamp("updated_at"),
        _timestamp("delivered_at", nullable=True),
        sa.UniqueConstraint("canonical_id", name="uq_delivery_canonical"),
        sa.CheckConstraint(_in("state", DELIVERY_STATES), name="ck_delivery_state"),
        sa.CheckConstraint(
            "external_id = canonical_id", name="ck_delivery_external_id"
        ),
        sa.CheckConstraint(
            "state <> 'succeeded' OR remote_id IS NOT NULL",
            name="ck_delivery_succeeded_has_remote",
        ),
        sa.CheckConstraint("attempts >= 1", name="ck_delivery_attempts"),
    )
    op.create_index("ix_delivery_state", "delivery", ["state"])


def downgrade() -> None:
    op.drop_index("ix_delivery_state", table_name="delivery")
    op.drop_table("delivery")
    op.drop_index("ix_import_observation_canonical", table_name="import_observation")
    op.drop_table("import_observation")
    op.drop_index(
        "ix_canonical_transaction_account_ref", table_name="canonical_transaction"
    )
    op.drop_index(
        "ix_canonical_transaction_account", table_name="canonical_transaction"
    )
    op.drop_table("canonical_transaction")
    op.drop_table("statement_import")
