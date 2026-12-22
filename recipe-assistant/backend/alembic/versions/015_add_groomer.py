from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "015"
down_revision: Union[str, None] = "014"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "picnic_ean_links",
        sa.Column("source", sa.String(), nullable=False, server_default="gtin"),
    )
    op.add_column(
        "picnic_ean_links", sa.Column("equivalent_checked_at", sa.DateTime(), nullable=True)
    )
    op.add_column(
        "dish_ingredients",
        sa.Column("link_state", sa.String(), nullable=False, server_default="new"),
    )
    # Every product linked so far was chosen by a person: the groomer must
    # leave those alone.
    op.execute("UPDATE dish_ingredients SET link_state = 'manual' WHERE picnic_id IS NOT NULL")
    op.add_column("inventory", sa.Column("groomed_at", sa.DateTime(), nullable=True))
    op.add_column("meal_plan_entries", sa.Column("groomed_at", sa.DateTime(), nullable=True))

    op.create_table(
        "groom_log",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("target", sa.String(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False, server_default=""),
        sa.Column("before", sa.JSON(), nullable=False),
        sa.Column("after", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("unsure", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("run_id", sa.String(), nullable=False, server_default=""),
    )
    op.create_index("ix_groom_log_kind", "groom_log", ["kind"])
    op.create_index("ix_groom_log_target", "groom_log", ["target"])
    op.create_index("ix_groom_log_status", "groom_log", ["status"])


def downgrade() -> None:
    # The code before 015 knows no source: it would take the groomer's "counts
    # as" products for what Picnic itself says about the EAN.
    op.execute("UPDATE picnic_ean_links SET picnic_id = NULL WHERE source = 'equivalent'")
    op.drop_index("ix_groom_log_status", table_name="groom_log")
    op.drop_index("ix_groom_log_target", table_name="groom_log")
    op.drop_index("ix_groom_log_kind", table_name="groom_log")
    op.drop_table("groom_log")
    op.drop_column("meal_plan_entries", "groomed_at")
    op.drop_column("inventory", "groomed_at")
    op.drop_column("dish_ingredients", "link_state")
    op.drop_column("picnic_ean_links", "equivalent_checked_at")
    op.drop_column("picnic_ean_links", "source")
