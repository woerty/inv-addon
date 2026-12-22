"""Every limit of the assistant, in one place.

Times are in seconds unless the name says otherwise; token counts are API
tokens.
"""

from __future__ import annotations

from datetime import timedelta

# --- One answer (turn) ---

#: Requests to Claude per answer, one repeated for unreadable tool input included.
#: Before the last but one, or once OUTPUT_BUDGET or SOFT_LIMIT_S is exceeded, Claude
#: is told that one round with tools is left; the round after that has none.
MAX_ROUNDS = 12
#: Picnic searches per answer.
MAX_SEARCHES_PER_TURN = 8
#: Picnic searches inside one search window of the shared Picnic pacer (30 min):
#: the assistant's own, and everybody's (groomer included) before the assistant stops.
MAX_OWN_SEARCHES_PER_WINDOW = 15
MAX_ALL_SEARCHES_PER_WINDOW = 80
#: How long the assistant leaves Picnic alone after a failed Picnic read.
PICNIC_REST_S = 600
#: How long the assistant waits for its turn at Picnic, and then for the answer
#: to its request (the Picnic library itself waits forever).
PICNIC_TIMEOUT_S = 60
#: A request nobody waits for any more keeps its slot of the shared pace (an
#: addition also restock_lock), so that nobody starts another beside it. After
#: this long its connection is taken for dead and both are given back; else the
#: groomer, and whoever takes something out of the inventory, would be stuck
#: until the add-on restarts. They still can be for longer: a request that hangs
#: while the shared client signs in keeps that client's login lock until it ends.
PICNIC_DEAD_S = 180
#: How long an addition to the cart waits for its turn while a reconcile fills
#: the cart: that takes about a second per rule, and more when others ask Picnic too.
CART_LOCK_WAIT_S = 120
#: Other Picnic requests (cart, deliveries) per answer, cache hits not counted.
MAX_PICNIC_READS_PER_TURN = 10
#: SQL queries per answer.
MAX_SELECTS_PER_TURN = 20
#: Output tokens per answer.
OUTPUT_BUDGET = 80_000
#: Wall clock per answer; the hard limit ends it at once, as the stop button does.
SOFT_LIMIT_S = 300
HARD_LIMIT_S = 480
#: Per model request.
MAX_TOKENS = 32_000
EFFORT = "high"
#: Answers running at once, over all threads (one per thread).
MAX_RUNNING_TURNS = 2

# --- Questions ---

MAX_QUESTION_CHARS = 4000
#: Of the name Home Assistant sends along.
MAX_AUTHOR_CHARS = 60

# --- Long threads ---

#: Input tokens of a thread at which the page suggests a new one, and at which
#: the thread takes no more questions.
THREAD_WARN_TOKENS = 150_000
THREAD_MAX_TOKENS = 400_000
#: Server-side clearing of old tool results (context management).
CLEAR_TRIGGER_TOKENS = 80_000
CLEAR_KEEP_TOOL_USES = 5
CLEAR_AT_LEAST_TOKENS = 20_000

# --- Picnic caches ---

CART_TTL_S = 60
#: Delivery overview and open deliveries.
ORDERS_TTL_S = 120
#: The same search term.
SEARCH_TTL_S = 600
#: Completed deliveries get_delivery_history fetches from Picnic per answer
#: (then they are archived).
HISTORY_FETCH_PER_TURN = 4

# --- Household tools ---

#: Days of the meal plan get_needs looks at, first and last included.
MAX_NEEDS_DAYS = 14
#: What get_consumption lists, the most active first: products, characters of
#: the whole result as JSON, and purchase dates per product (the last ones).
MAX_CONSUMPTION_PRODUCTS = 80
MAX_CONSUMPTION_CHARS = 20_000
MAX_PURCHASE_DATES = 8
#: How many days must be seen before get_consumption estimates how long the
#: stock lasts: four packs in the first four days say little.
MIN_ESTIMATE_DAYS = 7
#: Values describe_schema shows per column, the most frequent first.
MAX_COLUMN_VALUES = 20

# --- Proposals ---

#: An untapped proposal expires after this.
PROPOSAL_TTL = timedelta(hours=24)
#: Cart: lines per proposal, and the most of one product per line.
MAX_CART_LINES = 40
MAX_LINE_COUNT = 24
#: Plan: entries per proposal, and how many days ahead of today.
MAX_PLAN_ENTRIES = 14
PLAN_DAYS_AHEAD = 21
#: Stock: changes per proposal, and the most a product's stock (or a rule's target) may be set to.
MAX_STOCK_CHANGES = 20
MAX_STOCK_QUANTITY = 99
#: Characters of Claude's texts on a card. A line with a longer title, note or
#: reason is rejected; title and note as the ass3 link takes them, the planner
#: page has no limit. The card's own title or summary is cut.
MAX_ENTRY_TITLE = 120
MAX_ENTRY_NOTE = 300
MAX_REASON = 300
MAX_CARD_TITLE = 80
MAX_CARD_SUMMARY = 300
#: How long a tapped card waits for a row somebody else is just changing, before
#: the person is asked to tap again.
ROW_LOCK_WAIT_S = 1

# --- SQL tool ---

SQL_TIMEOUT_S = 5
#: Queries at once: the memory limit of Postgres counts per process, that is
#: per connection. One more waits this long for a free one.
SQL_POOL_SIZE = 2
SQL_POOL_WAIT_S = 3
SQL_MAX_ROWS = 200
SQL_MAX_CHARS = 20_000
SQL_MAX_CELL = 300
#: A result row larger than this is refused inside the database, before its
#: cells are cut; the tool reports it.
SQL_MAX_ROW_BYTES = 100_000

# --- Streaming ---

#: How long the hub keeps a finished turn's events for reconnecting pages.
HUB_KEEP_S = 600
#: A comment in a quiet stream, before somebody on the way takes it for dead.
PING_S = 15

# --- Prices (USD per million tokens) ---

PRICE_INPUT = 4.00
PRICE_OUTPUT = 20.00
PRICE_CACHE_READ = 0.20
PRICE_CACHE_WRITE_5M = 5.00
PRICE_CACHE_WRITE_1H = 8.00
