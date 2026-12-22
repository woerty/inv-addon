from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "017"
down_revision: Union[str, None] = "016"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "link_operations",
        sa.Column("op", sa.String(), primary_key=True),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_link_operations_created_at", "link_operations", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_link_operations_created_at", table_name="link_operations")
    op.drop_table("link_operations")
