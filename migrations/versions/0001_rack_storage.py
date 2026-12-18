"""Create the P1 rack storage schema."""

import sqlalchemy as sa
from alembic import op

revision = "0001_rack_storage"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "p1_racks",
        sa.Column("rack_id", sa.String(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("rack_type", sa.String(), nullable=False),
        sa.Column("row_count", sa.Integer(), nullable=False),
        sa.Column("column_count", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("taught", sa.Boolean(), nullable=False),
        sa.Column("physically_verified", sa.Boolean(), nullable=False),
        sa.Column("reference_mode", sa.String(), nullable=True),
        sa.Column("display_order", sa.Integer(), nullable=False, unique=True),
        sa.CheckConstraint("row_count > 0 AND column_count > 0", name="ck_rack_dimensions"),
        sa.CheckConstraint("revision >= 1", name="ck_rack_revision"),
        sa.CheckConstraint(
            "reference_mode IN ('live', 'simulation')", name="ck_rack_reference_mode"
        ),
    )
    op.create_table(
        "p1_rack_references",
        sa.Column("rack_id", sa.String(), primary_key=True),
        sa.Column("position_id", sa.String(), primary_key=True),
        sa.Column("x", sa.Float(), nullable=False),
        sa.Column("y", sa.Float(), nullable=False),
        sa.Column("z", sa.Float(), nullable=False),
        sa.ForeignKeyConstraint(["rack_id"], ["p1_racks.rack_id"], ondelete="CASCADE"),
        sa.CheckConstraint("position_id IN ('a1', 'a2', 'b1')", name="ck_rack_reference_position"),
    )
    op.create_table(
        "p1_rack_import_receipt",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source_sha256", sa.String(), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_rack_import_receipt_singleton"),
    )


def downgrade() -> None:
    op.drop_table("p1_rack_import_receipt")
    op.drop_table("p1_rack_references")
    op.drop_table("p1_racks")
