"""Store transaction-log amounts as exact fixed-point text instead of REAL.

Legacy rows hold an IEEE double (SQLite REAL / PostgreSQL double precision)
that was produced by ``float(Decimal(ofx_amount))``. Neither database's own
float-to-text cast is safe for recovering the original decimal: SQLite >= 3.4x
casts to up to 17 significant digits (``12345678901.2345`` becomes
``'12345678901.234501'``, ``0.1 + 0.2`` becomes ``'0.30000000000000004'``) and
PostgreSQL's ``float8::text`` emits the shortest round-trip form, which keeps
arithmetic artifacts. So the conversion reads each legacy value as a Python
float and formats it with 15 significant digits: a double that came from a
decimal with at most 15 significant digits (every amount Sure can store
exactly, see ``core.money``) is always recovered exactly, and the result is
rendered as a canonical fixed-point string (no exponent, no trailing zeros,
no negative zero). Trailing zeros of the original text (``5.10``) were already
lost when the value was stored as REAL and cannot be restored.

The same Python path is used for SQLite and PostgreSQL, so both produce
identical text. SQLite changes the column type in batch (table recreate) mode.

Downgrade converts the text back to a double. That is lossy by nature (it is
the legacy representation) and is only meant for rolling back a release.
"""

import math
from decimal import Decimal

import sqlalchemy as sa
from alembic import op

revision = "0002_exact_transaction_amount"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None

# Matches the 15 significant digits that core.money guarantees survive Sure.
_SIGNIFICANT_DIGITS = 15


def _table(amount_type) -> sa.Table:
    return sa.Table(
        "transaction",
        sa.MetaData(),
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("amount", amount_type),
    )


def legacy_float_to_text(value) -> str:
    """Canonical fixed-point text for a legacy REAL amount."""
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite amount")
    amount = Decimal(format(number, f".{_SIGNIFICANT_DIGITS}g"))
    if amount.is_zero():
        return "0"
    return format(amount, "f")


def _rewrite(connection, table, values) -> None:
    update = (
        table.update()
        .where(table.c.id == sa.bindparam("row_id"))
        .values(amount=sa.bindparam("new_amount"))
    )
    if values:
        connection.execute(
            update, [{"row_id": row_id, "new_amount": v} for row_id, v in values]
        )


def upgrade() -> None:
    connection = op.get_bind()
    legacy = _table(sa.Float)
    converted = []
    for row_id, value in connection.execute(sa.select(legacy.c.id, legacy.c.amount)):
        try:
            converted.append((row_id, legacy_float_to_text(value)))
        except (TypeError, ValueError):
            # Do not echo the amount itself into logs or error output.
            raise RuntimeError(
                f"transaction row {row_id} has an amount that cannot be "
                "converted exactly; correct it on a backup copy first"
            ) from None

    with op.batch_alter_table("transaction") as batch:
        batch.alter_column(
            "amount",
            existing_type=sa.Float(),
            type_=sa.String(),
            existing_nullable=False,
            postgresql_using="amount::text",
        )

    # Overwrite whatever the database's own cast produced.
    _rewrite(connection, _table(sa.String), converted)


def downgrade() -> None:
    connection = op.get_bind()
    current = _table(sa.String)
    restored = [
        (row_id, float(Decimal(value)))
        for row_id, value in connection.execute(
            sa.select(current.c.id, current.c.amount)
        )
    ]

    with op.batch_alter_table("transaction") as batch:
        batch.alter_column(
            "amount",
            existing_type=sa.String(),
            type_=sa.Float(),
            existing_nullable=False,
            postgresql_using="amount::double precision",
        )

    _rewrite(connection, _table(sa.Float), restored)
