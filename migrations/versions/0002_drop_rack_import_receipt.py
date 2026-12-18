"""Drop the retired P1 rack JSON import receipt."""

import sqlalchemy as sa
from alembic import op

revision = "0002_drop_rack_import_receipt"
down_revision = "0001_rack_storage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_table("p1_rack_import_receipt")


def downgrade() -> None:
    op.create_table(
        "p1_rack_import_receipt",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source_sha256", sa.String(), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_rack_import_receipt_singleton"),
    )
