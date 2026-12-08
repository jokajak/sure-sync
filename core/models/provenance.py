"""Import provenance, canonical identities and delivery state (revision 0003).

The tables are defined explicitly in ``0003_import_provenance``; these models
mirror them for the services in ``core.services.provenance``. Nothing in the
worker, web or CLI reads or writes them yet.

* ``statement_import``: one statement for one mapped account from one file,
  identified by the SHA-256 of the file bytes (never a filename or path).
* ``import_observation``: one row per statement row, with its normalized
  fingerprint and the reconciliation outcome from the #40 planner.
* ``canonical_transaction``: the durable identity of a real transaction. The
  UUID is generated client-side (uuid4), never derived from content, and
  never changed.
* ``delivery``: whether a canonical transaction has been sent to Sure. It is
  a separate state machine from reconciliation.

The legacy ``transaction`` log is untouched and is never used as identity.
"""

from datetime import date, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Date,
    DateTime,
    Index,
    String,
    UniqueConstraint,
)
from sqlmodel import Field, SQLModel

from core.helpers.clock import utc_now

UUID_LENGTH = 36


class ImportOutcome(StrEnum):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    # Stored, but at least one row needs review (no canonical assigned).
    PARTIAL = "partial"
    FAILED = "failed"


class ImportErrorCode(StrEnum):
    """Fixed failure codes for an import; never free text."""

    PARSE_ERROR = "parse_error"
    VALIDATION_ERROR = "validation_error"
    PLAN_ERROR = "plan_error"
    INTERNAL_ERROR = "internal_error"


class DeliveryState(StrEnum):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    # The request may or may not have reached Sure; a lookup must decide.
    AMBIGUOUS = "ambiguous"


class DeliveryErrorCode(StrEnum):
    """Fixed failure codes for a delivery attempt; never free text."""

    HTTP_CLIENT_ERROR = "http_client_error"
    HTTP_SERVER_ERROR = "http_server_error"
    CONNECTION_ERROR = "connection_error"
    INVALID_PAYLOAD = "invalid_payload"
    REMOTE_NOT_FOUND = "remote_not_found"
    INTERNAL_ERROR = "internal_error"
    # The client refused to send: Sure's idempotency support is not confirmed.
    IDEMPOTENCY_UNSUPPORTED = "idempotency_unsupported"
    # Only with ``ambiguous``: Sure answered for this external_id with an
    # entry that does not match (or ignored the key). Never re-sent
    # automatically; a person decides (core.services.delivery).
    REVIEW_REQUIRED = "review_required"


def _in(column: str, values) -> str:
    return f"{column} IN ({', '.join(repr(str(v)) for v in values)})"


def _naive_utc_column(nullable: bool = False) -> Any:
    if nullable:
        return Field(default=None, sa_type=DateTime(timezone=False), nullable=True)
    return Field(
        default_factory=utc_now, sa_type=DateTime(timezone=False), nullable=False
    )


class StatementImport(SQLModel, table=True):
    __tablename__ = "statement_import"
    __table_args__ = (
        UniqueConstraint(
            "account_id", "file_sha256", name="uq_statement_import_account_file"
        ),
        CheckConstraint(
            _in("outcome", ImportOutcome), name="ck_statement_import_outcome"
        ),
        CheckConstraint(
            "length(file_sha256) = 64", name="ck_statement_import_sha256_length"
        ),
        CheckConstraint(
            "NOT coverage_complete OR "
            "(coverage_start IS NOT NULL AND coverage_end IS NOT NULL)",
            name="ck_statement_import_complete_has_dates",
        ),
        CheckConstraint(
            "coverage_start IS NULL OR coverage_end IS NULL "
            "OR coverage_start <= coverage_end",
            name="ck_statement_import_coverage_order",
        ),
        CheckConstraint("attempt_count >= 1", name="ck_statement_import_attempts"),
        CheckConstraint(
            "evidence_generation >= 1", name="ck_statement_import_evidence_generation"
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    account_id: int = Field(foreign_key="account.id", nullable=False)
    file_sha256: str = Field(sa_type=String(64), nullable=False)
    source_format: str = Field(sa_type=String(16), nullable=False)
    profile_name: str | None = Field(default=None, sa_type=String(64))
    profile_version: int | None = Field(default=None)
    currency: str | None = Field(default=None, sa_type=String(3))
    coverage_start: date | None = Field(default=None, sa_type=Date)
    coverage_end: date | None = Field(default=None, sa_type=Date)
    coverage_complete: bool = Field(default=False, nullable=False)
    outcome: str = Field(
        default=ImportOutcome.PENDING.value, sa_type=String(16), nullable=False
    )
    error_code: str | None = Field(default=None, sa_type=String(32))
    # Result of the delivery phase of the latest run (revision 0004): a fixed
    # safe code (core.helpers.errors), or NULL when nothing is outstanding.
    # ``outcome`` stays local-reconciliation only: replay keys off it.
    delivery_error_code: str | None = Field(default=None, sa_type=String(64))
    attempt_count: int = Field(default=1, nullable=False)
    # Bumped whenever planning evidence (format, profile, currency, coverage)
    # of a pending/failed import changes; a plan is bound to the value it read.
    evidence_generation: int = Field(
        default=1, nullable=False, sa_column_kwargs={"server_default": "1"}
    )
    created_at: datetime = _naive_utc_column()
    updated_at: datetime = _naive_utc_column()
    completed_at: datetime | None = _naive_utc_column(nullable=True)


class CanonicalTransaction(SQLModel, table=True):
    __tablename__ = "canonical_transaction"
    __table_args__ = (
        CheckConstraint(
            f"length(canonical_id) = {UUID_LENGTH}",
            name="ck_canonical_transaction_uuid_length",
        ),
        Index("ix_canonical_transaction_account", "account_id"),
        Index("ix_canonical_transaction_account_ref", "account_id", "stable_ref"),
    )

    canonical_id: str = Field(sa_type=String(UUID_LENGTH), primary_key=True)
    account_id: int = Field(foreign_key="account.id", nullable=False)
    posted_on: date = Field(sa_type=Date, nullable=False)
    # Exact fixed-point text, signed as in the statement (like transaction.amount).
    amount: str = Field(sa_type=String, nullable=False)
    currency: str = Field(sa_type=String(3), nullable=False)
    description_key: str = Field(sa_type=String, nullable=False)
    stable_ref: str | None = Field(default=None, sa_type=String)
    first_import_id: int | None = Field(default=None, foreign_key="statement_import.id")
    created_at: datetime = _naive_utc_column()


class ImportObservation(SQLModel, table=True):
    __tablename__ = "import_observation"
    __table_args__ = (
        UniqueConstraint(
            "import_id", "row_index", name="uq_import_observation_row_index"
        ),
        UniqueConstraint("import_id", "row_key", name="uq_import_observation_row_key"),
        # At most one observation per canonical transaction per import (and
        # so per account: an import belongs to one account). NULLs (rows in
        # review) never conflict on SQLite or PostgreSQL.
        UniqueConstraint(
            "import_id", "canonical_id", name="uq_import_observation_canonical"
        ),
        CheckConstraint(
            _in("outcome", ("new", "match", "review")),
            name="ck_import_observation_outcome",
        ),
        CheckConstraint(
            "(outcome = 'review' AND canonical_id IS NULL) OR "
            "(outcome <> 'review' AND canonical_id IS NOT NULL)",
            name="ck_import_observation_link",
        ),
        Index("ix_import_observation_canonical", "canonical_id"),
    )

    id: int | None = Field(default=None, primary_key=True)
    import_id: int = Field(foreign_key="statement_import.id", nullable=False)
    # Position in the import's observation sequence (0-based).
    row_index: int = Field(nullable=False)
    # The planner's import-local row ID.
    row_key: str = Field(sa_type=String, nullable=False)
    posted_on: date = Field(sa_type=Date, nullable=False)
    amount: str = Field(sa_type=String, nullable=False)
    currency: str = Field(sa_type=String(3), nullable=False)
    description_key: str = Field(sa_type=String, nullable=False)
    stable_ref: str | None = Field(default=None, sa_type=String)
    # Allow-listed, non-sensitive normalized fields only (see the service).
    source_metadata: dict | None = Field(default=None, sa_type=JSON)
    outcome: str = Field(sa_type=String(16), nullable=False)
    reason: str = Field(sa_type=String(32), nullable=False)
    canonical_id: str | None = Field(
        default=None,
        sa_type=String(UUID_LENGTH),
        foreign_key="canonical_transaction.canonical_id",
    )
    # REVIEW candidates, sorted; never treated as a link.
    candidate_ids: list | None = Field(default=None, sa_type=JSON)
    created_at: datetime = _naive_utc_column()


class Delivery(SQLModel, table=True):
    __tablename__ = "delivery"
    __table_args__ = (
        # One delivery per canonical transaction: re-mapping an account to a
        # different Sure account never silently re-delivers.
        UniqueConstraint("canonical_id", name="uq_delivery_canonical"),
        CheckConstraint(_in("state", DeliveryState), name="ck_delivery_state"),
        CheckConstraint("external_id = canonical_id", name="ck_delivery_external_id"),
        CheckConstraint(
            "state <> 'succeeded' OR remote_id IS NOT NULL",
            name="ck_delivery_succeeded_has_remote",
        ),
        CheckConstraint("attempts >= 1", name="ck_delivery_attempts"),
        Index("ix_delivery_state", "state"),
    )

    id: int | None = Field(default=None, primary_key=True)
    canonical_id: str = Field(
        sa_type=String(UUID_LENGTH),
        foreign_key="canonical_transaction.canonical_id",
        nullable=False,
    )
    sure_account_id: str = Field(sa_type=String, nullable=False)
    state: str = Field(sa_type=String(16), nullable=False)
    external_id: str = Field(sa_type=String(UUID_LENGTH), nullable=False)
    remote_id: str | None = Field(default=None, sa_type=String)
    attempts: int = Field(default=1, nullable=False)
    last_error_code: str | None = Field(default=None, sa_type=String(32))
    created_at: datetime = _naive_utc_column()
    updated_at: datetime = _naive_utc_column()
    delivered_at: datetime | None = _naive_utc_column(nullable=True)
