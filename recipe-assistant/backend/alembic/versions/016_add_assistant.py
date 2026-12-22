from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "016"
down_revision: Union[str, None] = "015"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: The assistant's read-only views (app/models/views.py), SQL frozen as of this revision.
#: run.sh grants SELECT on every public v_* view to the role assistant_ro after migrating.
_VIEW_SQL = {
    "v_inventory": """
        SELECT i.barcode, i.name, i.quantity, i.category, s.name AS location,
               i.expiration_date, i.added_date AS added_at, i.updated_date AS updated_at,
               i.is_pinned AS pinned
        FROM inventory i
        LEFT JOIN storage_locations s ON s.id = i.storage_location_id
    """,
    "v_inventory_log": """
        SELECT id, barcode, action, name, quantity_before, quantity_after, details,
               "timestamp" AS logged_at_local
        FROM inventory_log
    """,
    "v_storage_locations": "SELECT id, name FROM storage_locations",
    "v_persons": "SELECT id, name, preferences FROM persons",
    "v_picnic_products": """
        SELECT picnic_id, ean, name, unit_quantity, last_price_cents, last_seen
        FROM picnic_products
    """,
    "v_product_links": "SELECT ean, picnic_id, source FROM picnic_ean_links",
    "v_restock_rules": """
        SELECT barcode, picnic_id, name, min_quantity, target_quantity, updated_at
        FROM tracked_products
    """,
    "v_deliveries": """
        SELECT d.delivery_id, d.status, d.delivered_at AS delivered_at_utc,
               d.total_price_cents,
               (SELECT COUNT(*) FROM picnic_delivery_lines l
                WHERE l.delivery_id = d.delivery_id) AS line_count,
               EXISTS (SELECT 1 FROM picnic_delivery_imports m
                       WHERE m.delivery_id = d.delivery_id) AS imported
        FROM picnic_deliveries d
    """,
    "v_delivery_lines": """
        SELECT delivery_id, position, picnic_id, name, unit_quantity, quantity, price_cents,
               line_total_cents
        FROM picnic_delivery_lines
    """,
    "v_cat_foods": "SELECT id, name, unit, amounts FROM cat_foods",
    "v_cat_feedings": "SELECT id, food, amount, unit, fed_at AS fed_at_utc FROM cat_feedings",
    "v_dishes": "SELECT id, name, description, instructions, servings, draft FROM dishes",
    "v_dish_ingredients": """
        SELECT dish_id, position, name, amount, staple, picnic_id, picnic_name, packs,
               link_state
        FROM dish_ingredients
    """,
    "v_meal_plan": """
        SELECT id, day, slot, position, dish_id, title, note, servings, proposed
        FROM meal_plan_entries
    """,
    "v_meal_plan_persons": "SELECT entry_id, person_id FROM meal_plan_entry_persons",
    "v_groom_log": """
        SELECT id, created_at, kind, target, summary, reason, status, unsure
        FROM groom_log
    """,
}
VIEW_NAMES = tuple(_VIEW_SQL)


def upgrade() -> None:
    op.create_table(
        "assistant_threads",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("title", sa.String(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("last_input_tokens", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_table(
        "assistant_turns",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "thread_id",
            sa.Integer(),
            sa.ForeignKey("assistant_threads.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("author", sa.String(), nullable=False, server_default=""),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("partial_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("started_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cache_read_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cache_write_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cost_usd_micros", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("models", sa.String(), nullable=False, server_default=""),
    )
    op.create_index("ix_assistant_turns_thread_id", "assistant_turns", ["thread_id"])
    op.create_table(
        "assistant_messages",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "thread_id",
            sa.Integer(),
            sa.ForeignKey("assistant_threads.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "turn_id",
            sa.Integer(),
            sa.ForeignKey("assistant_turns.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(), nullable=False),
        sa.Column("content", sa.JSON(), nullable=False),
        sa.Column("synthetic", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("thread_id", "seq", name="uq_assistant_messages_thread_id_seq"),
    )
    op.create_index("ix_assistant_messages_thread_id", "assistant_messages", ["thread_id"])
    op.create_table(
        "assistant_proposals",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "thread_id",
            sa.Integer(),
            sa.ForeignKey("assistant_threads.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "turn_id",
            sa.Integer(),
            sa.ForeignKey("assistant_turns.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("tool_use_id", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("decided_at", sa.DateTime(), nullable=True),
        sa.Column("reported_at", sa.DateTime(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_assistant_proposals_thread_id", "assistant_proposals", ["thread_id"])
    op.create_index("ix_assistant_proposals_status", "assistant_proposals", ["status"])
    op.create_table(
        "picnic_deliveries",
        sa.Column("delivery_id", sa.String(), primary_key=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("delivered_at", sa.DateTime(), nullable=True),
        sa.Column("window_end", sa.DateTime(), nullable=True),
        sa.Column("total_price_cents", sa.Integer(), nullable=True),
        sa.Column("fetched_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        "picnic_delivery_lines",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "delivery_id",
            sa.String(),
            sa.ForeignKey("picnic_deliveries.delivery_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("picnic_id", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("unit_quantity", sa.String(), nullable=True),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("price_cents", sa.Integer(), nullable=True),
        sa.Column("line_total_cents", sa.Integer(), nullable=True),
    )
    op.create_index(
        "ix_picnic_delivery_lines_delivery_id", "picnic_delivery_lines", ["delivery_id"]
    )
    for name, sql in _VIEW_SQL.items():
        op.execute(f"CREATE VIEW {name} AS {sql}")


def downgrade() -> None:
    for name in reversed(VIEW_NAMES):
        op.execute(f"DROP VIEW {name}")
    op.drop_index("ix_picnic_delivery_lines_delivery_id", table_name="picnic_delivery_lines")
    op.drop_table("picnic_delivery_lines")
    op.drop_table("picnic_deliveries")
    op.drop_index("ix_assistant_proposals_status", table_name="assistant_proposals")
    op.drop_index("ix_assistant_proposals_thread_id", table_name="assistant_proposals")
    op.drop_table("assistant_proposals")
    op.drop_index("ix_assistant_messages_thread_id", table_name="assistant_messages")
    op.drop_table("assistant_messages")
    op.drop_index("ix_assistant_turns_thread_id", table_name="assistant_turns")
    op.drop_table("assistant_turns")
    op.drop_table("assistant_threads")
