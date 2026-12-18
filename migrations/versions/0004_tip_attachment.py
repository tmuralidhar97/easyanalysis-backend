"""Persist the P1 tip attachment and any outstanding transfer."""

import sqlalchemy as sa
from alembic import op

revision = "0004_tip_attachment"
down_revision = "0003_tip_inventory"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "p1_tip_attachment",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("rack_id", sa.String(), nullable=True),
        sa.Column("position_id", sa.String(), nullable=True),
        sa.Column("rack_revision", sa.Integer(), nullable=True),
        sa.Column("operation", sa.String(), nullable=True),
        sa.Column("operation_id", sa.Uuid(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_tip_attachment_singleton"),
        sa.CheckConstraint(
            "status IN ('empty', 'moving', 'awaiting_confirmation', 'attached', 'unresolved')",
            name="ck_tip_attachment_status",
        ),
        sa.CheckConstraint("rack_id IS NULL OR rack_id = 'TU'", name="ck_tip_attachment_rack"),
        sa.ForeignKeyConstraint(
            ["rack_id", "position_id"],
            ["p1_tip_inventory.rack_id", "p1_tip_inventory.position_id"],
        ),
    )


def downgrade() -> None:
    op.drop_table("p1_tip_attachment")
