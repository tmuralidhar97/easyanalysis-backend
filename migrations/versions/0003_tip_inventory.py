"""Add P1 pipette tip inventory."""

import sqlalchemy as sa
from alembic import op

revision = "0003_tip_inventory"
down_revision = "0002_drop_rack_import_receipt"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "p1_tip_inventory",
        sa.Column("rack_id", sa.String(), primary_key=True),
        sa.Column("position_id", sa.String(), primary_key=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["rack_id"], ["p1_racks.rack_id"], ondelete="RESTRICT"),
        sa.CheckConstraint(
            "status IN ('available', 'in_use', 'used', 'empty', 'unknown')",
            name="ck_tip_inventory_status",
        ),
    )


def downgrade() -> None:
    op.drop_table("p1_tip_inventory")
