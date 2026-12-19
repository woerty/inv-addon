from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "014"
down_revision: Union[str, None] = "013"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "dishes",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("instructions", sa.Text(), nullable=False, server_default=""),
        sa.Column("servings", sa.Integer(), nullable=False, server_default="2"),
        sa.Column("draft", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        "dish_ingredients",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "dish_id",
            sa.Integer(),
            sa.ForeignKey("dishes.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("amount", sa.String(), nullable=False, server_default=""),
        sa.Column("staple", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("picnic_id", sa.String(), nullable=True),
        sa.Column("picnic_name", sa.String(), nullable=True),
        sa.Column("packs", sa.Float(), nullable=False, server_default="1"),
    )
    op.create_index("ix_dish_ingredients_dish_id", "dish_ingredients", ["dish_id"])
    op.create_index("ix_dish_ingredients_picnic_id", "dish_ingredients", ["picnic_id"])
    op.create_table(
        "meal_plan_entries",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("slot", sa.String(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "dish_id",
            sa.Integer(),
            sa.ForeignKey("dishes.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("note", sa.String(), nullable=False, server_default=""),
        sa.Column("servings", sa.Integer(), nullable=True),
        sa.Column("proposed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_meal_plan_entries_day", "meal_plan_entries", ["day"])
    op.create_index("ix_meal_plan_entries_dish_id", "meal_plan_entries", ["dish_id"])
    op.create_table(
        "meal_plan_entry_persons",
        sa.Column(
            "entry_id",
            sa.Integer(),
            sa.ForeignKey("meal_plan_entries.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "person_id",
            sa.Integer(),
            sa.ForeignKey("persons.id", ondelete="CASCADE"),
            primary_key=True,
        ),
    )


def downgrade() -> None:
    op.drop_table("meal_plan_entry_persons")
    op.drop_index("ix_meal_plan_entries_dish_id", table_name="meal_plan_entries")
    op.drop_index("ix_meal_plan_entries_day", table_name="meal_plan_entries")
    op.drop_table("meal_plan_entries")
    op.drop_index("ix_dish_ingredients_picnic_id", table_name="dish_ingredients")
    op.drop_index("ix_dish_ingredients_dish_id", table_name="dish_ingredients")
    op.drop_table("dish_ingredients")
    op.drop_table("dishes")
