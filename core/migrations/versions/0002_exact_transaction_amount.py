"""Store transaction-log amounts as exact fixed-point text instead of REAL.

Legacy rows hold an IEEE double (SQLite REAL / PostgreSQL double precision)
that was produced by ``float(Decimal(ofx_amount))``. Neither database's own
float-to-text cast is a dependable, engine-independent rendering (SQLite
>= 3.4x casts to up to 17 significant digits, ``12345678901.2345`` becomes
``'12345678901.234501'``), so the conversion reads each legacy value as a
Python float and renders its *shortest round-trip* representation
(``repr``) as canonical fixed-point text: no exponent, no trailing zeros,
no negative zero.

The conversion is lossless with respect to the stored double:
``float(new_text) == old_value`` for every row, so two distinct legacy values
always stay distinct. A value that came from a short decimal (``12.34``)
comes back as that decimal. A value the old importer stored with more digits
than a double can hold, or an arithmetic artifact such as ``0.1 + 0.2``, keeps
its round-trip form (``0.30000000000000004``) instead of being rounded onto a
neighbouring value. Digits already lost when the value was stored as REAL
(including trailing zeros, ``5.10`` stored as ``5.1``) cannot be recovered.

Before any schema change, every converted value is checked to round-trip to
its original double; if any does not, the upgrade stops and names only the
affected row ids (never amounts). The written text is read back and checked
again after the column change.

The same Python path is used for SQLite and PostgreSQL, so both produce
identical text. SQLite changes the column type in batch (table recreate) mode.

Downgrade converts the text back to a double. For rows written by this
upgrade it restores the original double exactly; amounts written later as
text are rounded to the nearest double, as the legacy schema always did.
"""

import math
from decimal import Context, Decimal

import sqlalchemy as sa
from alembic import op

revision = "0002_exact_transaction_amount"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None


def _table(amount_type) -> sa.Table:
    return sa.Table(
        "transaction",
        sa.MetaData(),
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("amount", amount_type),
    )


def legacy_float_to_text(value) -> str | None:
    """Canonical fixed-point text that round-trips to the legacy double.

    ``None`` (NULL) is passed through unchanged.
    """
    if value is None:
        return None
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite amount")
    if number == 0:
        return "0"
    # repr() is the shortest string that round-trips (at most 17 significant
    # digits); normalize in a context wide enough that it cannot round.
    amount = Decimal(repr(number)).normalize(Context(prec=32))
    return format(amount, "f")


def round_trip_failures(rows) -> list:
    """Ids of ``(row_id, original, text)`` rows whose text is not lossless."""
    failures = []
    for row_id, original, converted in rows:
        if original is None:
            if converted is not None:
                failures.append(row_id)
            continue
        try:
            if converted is None or float(Decimal(converted)) != float(original):
                failures.append(row_id)
        except (TypeError, ValueError, ArithmeticError):
            failures.append(row_id)
    return failures


def _abort(row_ids, stage) -> None:
    # Name only row ids: never echo amounts into logs or error output.
    ids = ", ".join(str(row_id) for row_id in sorted(row_ids))
    if stage == "preflight":
        outcome = "the upgrade stopped before changing the schema"
    else:
        outcome = "restore the database backup taken before upgrading"
    raise RuntimeError(
        f"amount migration {stage} failed: transaction rows [{ids}] would not "
        f"keep their stored value exactly; {outcome} and report these row ids "
        "(see docs/database.md, 'Upgrading: amount migration')"
    )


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
    originals = {}
    converted = []
    unconvertible = []
    for row_id, value in connection.execute(sa.select(legacy.c.id, legacy.c.amount)):
        originals[row_id] = value
        try:
            converted.append((row_id, legacy_float_to_text(value)))
        except (TypeError, ValueError, ArithmeticError):
            unconvertible.append(row_id)
    if unconvertible:
        _abort(unconvertible, "preflight")

    # Preflight: every new value must give back exactly the stored double.
    failures = round_trip_failures(
        (row_id, originals[row_id], text) for row_id, text in converted
    )
    if failures:
        _abort(failures, "preflight")

    with op.batch_alter_table("transaction") as batch:
        batch.alter_column(
            "amount",
            existing_type=sa.Float(),
            type_=sa.String(),
            existing_nullable=False,
            postgresql_using="amount::text",
        )

    # Overwrite whatever the database's own cast produced.
    current = _table(sa.String)
    _rewrite(connection, current, converted)

    # Verify what was actually written (raising rolls the migration back
    # where the database supports transactional DDL).
    failures = round_trip_failures(
        (row_id, originals.get(row_id), text)
        for row_id, text in connection.execute(
            sa.select(current.c.id, current.c.amount)
        )
    )
    if failures:
        _abort(failures, "verification")


def downgrade() -> None:
    connection = op.get_bind()
    current = _table(sa.String)
    restored = [
        (row_id, None if value is None else float(Decimal(value)))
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
