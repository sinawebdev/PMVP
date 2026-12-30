"""Remember why a payroll run's tax calculation failed.

Revision ID: e1a2026b1230
Revises: d8f2026b1123
Create Date: 2026-12-30

A run whose statutory calculation fails keeps the uploaded figures, and nothing
on the row said so. The risk gate could accept it, and it could then be approved
with no PAYE or SSNIT taken. The gate now holds such a run and approval refuses
it. NULL on every existing row: a run calculated before this is not re-judged.
"""

from alembic import op
import sqlalchemy as sa

revision = "e1a2026b1230"
down_revision = "d8f2026b1123"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("payroll_run") as batch:
        batch.add_column(sa.Column("calculation_error", sa.String(length=500), nullable=True))


def downgrade():
    with op.batch_alter_table("payroll_run") as batch:
        batch.drop_column("calculation_error")
