"""Record the delivery-phase result of an import.

Adds the nullable ``statement_import.delivery_error_code`` (a fixed code such
as ``sure_idempotency_unsupported:probe``, never free text). ``outcome`` keeps
describing local reconciliation only: replay and idempotent re-import key off
it, so it is not overloaded with delivery results. ``NULL`` means no
delivery-phase problem has been recorded. Existing rows are unchanged.
"""

import sqlalchemy as sa
from alembic import op

revision = "0004_import_delivery_result"
down_revision = "0003_import_provenance"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("statement_import") as batch:
        batch.add_column(sa.Column("delivery_error_code", sa.String(64)))


def downgrade() -> None:
    with op.batch_alter_table("statement_import") as batch:
        batch.drop_column("delivery_error_code")
