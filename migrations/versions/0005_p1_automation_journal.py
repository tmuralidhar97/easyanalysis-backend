"""Persist the last supervised P1 automation run in each mode."""

import sqlalchemy as sa
from alembic import op

revision = "0005_p1_automation_journal"
down_revision = "0004_tip_attachment"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "p1_automation_journal",
        sa.Column("mode", sa.String(), primary_key=True),
        sa.Column("snapshot", sa.JSON(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("p1_automation_journal")
