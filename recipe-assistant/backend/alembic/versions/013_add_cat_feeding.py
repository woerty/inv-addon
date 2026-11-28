from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "013"
down_revision: Union[str, None] = "012"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    foods = op.create_table(
        "cat_foods",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("name", sa.String(), nullable=False, unique=True),
        sa.Column("unit", sa.String(), nullable=False, server_default=""),
        sa.Column("amounts", sa.Text(), nullable=False, server_default="[1]"),
    )
    op.create_table(
        "cat_feedings",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("food", sa.String(), nullable=False),
        sa.Column("amount", sa.Float(), nullable=False),
        sa.Column("unit", sa.String(), nullable=False, server_default=""),
        sa.Column("fed_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_cat_feedings_fed_at", "cat_feedings", ["fed_at"])
    # A starting set, so the terminal has something to offer right away.
    # Editable on the web page. Short names: the terminal shows them on
    # buttons a third of the screen wide.
    op.bulk_insert(
        foods,
        [
            {"name": "Nass", "unit": "Beutel", "amounts": "[0.5, 1, 2]"},
            {"name": "Trocken", "unit": "g", "amounts": "[10, 20, 30, 50]"},
            {"name": "Leckerli", "unit": "Stück", "amounts": "[1, 2, 3, 5]"},
        ],
    )


def downgrade() -> None:
    op.drop_index("ix_cat_feedings_fed_at", table_name="cat_feedings")
    op.drop_table("cat_feedings")
    op.drop_table("cat_foods")
