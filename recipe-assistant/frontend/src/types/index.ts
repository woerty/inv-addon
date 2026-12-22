export interface StorageLocation {
  id: number;
  name: string;
}

export interface InventoryItem {
  id: number;
  barcode: string;
  name: string;
  quantity: number;
  category: string;
  storage_location: StorageLocation | null;
  expiration_date: string | null;
  image_url: string | null;
  include_in_sheet: boolean;
  added_date: string;
  updated_date: string;
}

export interface Recipe {
  name: string;
  short_description: string;
  ingredients: string[];
  instructions: string;
}

export interface Person {
  id: number;
  name: string;
  preferences: string;
}

// --- Cats ---

export interface CatFood {
  id: number;
  name: string;
  unit: string;
  amounts: number[]; // offered as buttons, on the terminal and here
}

export interface CatFeeding {
  id: number;
  food: string;
  amount: number;
  unit: string;
  fed_at: string; // UTC, ISO 8601 with offset
  seconds_ago: number;
}

export interface CatFoodTotal {
  food: string;
  unit: string;
  amount: number;
  count: number;
}

export interface CatsStatus {
  foods: CatFood[];
  last: CatFeeding | null;
  today: CatFoodTotal[];
}

// --- Picnic ---

export interface PicnicStatus {
  enabled: boolean;
  needs_login: boolean;
  account: { first_name: string; last_name: string; email: string } | null;
}

export type PicnicLoginChannel = "SMS" | "EMAIL";

export type PicnicLoginStartStatus = "ok" | "awaiting_2fa";

export interface MatchSuggestion {
  inventory_barcode: string;
  inventory_name: string;
  score: number;
  reason: string;
}

export interface ImportCandidate {
  picnic_id: string;
  picnic_name: string;
  picnic_image_id: string | null;
  picnic_unit_quantity: string | null;
  ordered_quantity: number;
  match_suggestions: MatchSuggestion[];
  best_confidence: number;
}

export interface ImportDelivery {
  delivery_id: string;
  delivered_at: string | null;
  items: ImportCandidate[];
}

export interface ImportFetchResponse {
  deliveries: ImportDelivery[];
}

export type ImportAction = "match_existing" | "create_new" | "skip";

export interface ImportDecision {
  picnic_id: string;
  action: ImportAction;
  target_barcode?: string | null;
  scanned_ean?: string | null;
  storage_location?: string | null;
  expiration_date?: string | null;
}

export interface ImportCommitResponse {
  imported: number;
  created: number;
  skipped: number;
  promoted: number;
}

export interface PicnicSearchResult {
  picnic_id: string;
  name: string;
  unit_quantity: string | null;
  image_id: string | null;
  price_cents: number | null;
}

// ── Cart (Picnic as source of truth) ──────────────────────────────

export interface CartItem {
  picnic_id: string;
  name: string;
  quantity: number;
  unit_quantity: string | null;
  image_id: string | null;
  price_cents: number | null;
  total_price_cents: number | null;
}

export interface Cart {
  items: CartItem[];
  total_items: number;
  total_price_cents: number;
}

// ── Delivery slots / checkout ─────────────────────────────────────

export interface DeliverySlot {
  slot_id: string;
  window_start: string;
  window_end: string;
  cut_off_time: string | null;
  is_available: boolean;
  selected: boolean;
  reserved: boolean;
  minimum_order_value_cents: number | null;
}

export interface DeliverySlotsResponse {
  slots: DeliverySlot[];
  selected_slot_id: string | null;
  cart_total_price_cents: number;
}

/** What the order dialog showed; the backend refuses to order anything else. */
export interface OrderShown {
  /** picnic_id -> count */
  expected_items: Record<string, number>;
  expected_count: number;
  expected_total_cents: number;
  expected_slot_id: string;
}

export interface OrderPlacedResult {
  order_id: string;
  /** "FINISHED"; anything else: sent, but Picnic did not confirm it. */
  status: string;
  total_price_cents: number | null;
}

// ── Pending Orders ────────────────────────────────────────────────

export interface PendingOrderItem {
  picnic_id: string;
  name: string;
  quantity: number;
  image_id: string | null;
  price_cents: number | null;
  promo_price_cents: number | null;
  promo_text: string | null;
}

export interface PendingOrder {
  delivery_id: string;
  status: string;
  delivery_time: string | null;
  /** The booked window. */
  slot_start: string | null;
  slot_end: string | null;
  /** When Picnic expects to be there; only on the day of the delivery. */
  eta_start: string | null;
  eta_end: string | null;
  /** When it arrived; null for one on its way. */
  delivered_at: string | null;
  /** null: Picnic did not give the order's details. */
  total_items: number | null;
  total_price_cents: number | null;
  items: PendingOrderItem[];
}

export interface OfferItem {
  picnic_id: string;
  name: string;
  image_id: string | null;
  unit_quantity: string | null;
  price_cents: number | null;
  original_price_cents: number | null;
  promo_label: string | null;
}

export interface OffersResponse {
  offers: OfferItem[];
}

export interface RecentOrdersResponse {
  /** On their way, the soonest first; then the delivered ones asked for. */
  orders: PendingOrder[];
}

// ── Product Detail ────────────────────────────────────────────────

export interface BundleTier {
  picnic_id: string;
  quantity: number;
  unit_price_cents: number | null;
  total_price_cents: number | null;
  savings_text: string | null;
}

export interface ProductDetail {
  picnic_id: string;
  name: string;
  unit_quantity: string | null;
  image_id: string | null;
  price_cents: number | null;
  description: string | null;
  in_cart: number;
  on_order: number;
  inventory_quantity: number;
  is_subscribed: boolean;
  bundles: BundleTier[];
}

// ── Categories ────────────────────────────────────────────────────

export interface CategoryItem {
  picnic_id: string;
  name: string;
  unit_quantity: string | null;
  image_id: string | null;
  price_cents: number | null;
}

export interface SubCategory {
  id: string;
  name: string;
  image_id: string | null;
  items: CategoryItem[];
}

export interface PicnicCategory {
  id: string;
  name: string;
  image_id: string | null;
  children: SubCategory[];
}

// Tracked products (auto-restock)
export interface TrackedProduct {
  barcode: string;
  picnic_id: string;
  name: string;
  picnic_name: string;
  picnic_image_id: string | null;
  picnic_unit_quantity: string | null;
  min_quantity: number;
  target_quantity: number;
  /** Stock across every inventory row of the Picnic product. */
  current_quantity: number;
  below_threshold: boolean;
  created_at: string;
  updated_at: string;
  /** Inventory barcodes counted towards the rule (all EANs of the product). */
  inventory_barcodes: string[];
}

export interface ReconcileResult {
  checked: number;
  resolved: number;
  added: { name: string; quantity: number }[];
  failed: string[];
  /** Rules left alone: a row that looks like the product isn't linked yet. */
  skipped: string[];
}

export interface TrackedProductCreate {
  barcode?: string | null;
  picnic_id?: string;
  name?: string;
  min_quantity: number;
  target_quantity: number;
}

export interface TrackedProductUpdate {
  min_quantity?: number;
  target_quantity?: number;
}

export interface ResolvePreview {
  resolved: boolean;
  picnic_id: string | null;
  picnic_name: string | null;
  picnic_image_id: string | null;
  picnic_unit_quantity: string | null;
  reason: string | null;
}

export interface PromoteBarcodeResponse {
  tracked: TrackedProduct;
  merged: boolean;
}

// ── Dashboard ────────────────────────────────────────────────────

export interface PinnedProduct {
  barcode: string;
  name: string;
  quantity: number;
  min_quantity: number | null;
  image_url: string | null;
}

export interface LowStockItem {
  barcode: string;
  name: string;
  quantity: number;
  min_quantity: number;
}

export interface ActivityEntry {
  action: string;
  barcode: string;
  product_name: string;
  details: string | null;
  timestamp: string;
  /** Around the entry, where it changed the amount; null on old entries. */
  quantity_before: number | null;
  quantity_after: number | null;
}

export interface TrendSeries {
  category: string;
  data: number[];
}

export interface ConsumptionTrend {
  labels: string[];
  series: TrendSeries[];
}

export interface TopConsumer {
  barcode: string;
  name: string;
  count: number;
  sparkline: number[];
}

export interface CategoryCount {
  category: string;
  inventory_count: number;
  on_order_count: number;
}

export interface WeeklyCost {
  week: string;
  cents: number;
}

export interface RestockCosts {
  total_cents: number;
  previous_period_cents: number;
  weekly: WeeklyCost[];
}

export interface StorageLocationCount {
  name: string;
  item_count: number;
}

export interface DashboardSummary {
  pinned_products: PinnedProduct[];
  low_stock: LowStockItem[];
  recent_activity: ActivityEntry[];
  consumption_trend: ConsumptionTrend;
  top_consumers: TopConsumer[];
  categories: CategoryCount[];
  restock_costs: RestockCosts;
  storage_locations: StorageLocationCount[];
}

export interface ProductHistoryEntry {
  timestamp: string;
  quantity_after: number;
  action: string;
}

export interface ProductStats {
  total_consumed: number;
  avg_per_week: number;
  times_restocked: number;
  total_cost_cents: number;
  estimated_days_remaining: number | null;
}

export interface DashboardProductDetail {
  barcode: string;
  name: string;
  current_quantity: number;
  min_quantity: number | null;
  history: ProductHistoryEntry[];
  stats: ProductStats;
}

// ── Meal planner ──────────────────────────────────────────────────

export type MealSlot = "frueh" | "mittag" | "abend";

/** Who linked an ingredient's Picnic product: "new" waits for the groomer,
 *  "auto" and "unsure" are the groomer's (unsure: please check), "manual" a
 *  person's, "none" no product wanted or found. */
export type LinkState = "new" | "auto" | "unsure" | "manual" | "none";

export interface DishIngredientInput {
  name: string;
  amount: string;
  /** Kept in the house anyway (salt, oil): never on the shopping list. */
  staple: boolean;
  picnic_id: string | null;
  picnic_name: string | null;
  /** Packs of the Picnic product one batch of the dish uses. */
  packs: number;
  /** Sent back as loaded, except after an edit: left out once a person changes
   *  the name, product or packs (the server decides again), "new" when only the
   *  amount of an automatic link changed (the groomer estimates the packs
   *  again), "none" when the product was removed (nobody links it again). */
  link_state?: LinkState;
}

export interface DishIngredient extends DishIngredientInput {
  id: number;
}

export interface DishInput {
  name: string;
  description: string;
  instructions: string;
  servings: number;
  ingredients: DishIngredientInput[];
}

export interface Dish extends Omit<DishInput, "ingredients"> {
  id: number;
  /** Created by the planning assistant, not accepted yet. */
  draft: boolean;
  ingredients: DishIngredient[];
}

export interface PlanEntry {
  id: number;
  /** ISO date, e.g. "2026-12-21". */
  day: string;
  slot: MealSlot;
  position: number;
  dish_id: number | null;
  title: string;
  note: string;
  /** Portions cooked; null = one per person eating. */
  servings: number | null;
  /** Suggested by the planning assistant, not accepted yet. */
  proposed: boolean;
  person_ids: number[];
}

export interface PlanEntryInput {
  day: string;
  slot: MealSlot;
  dish_id?: number | null;
  title?: string;
  /** Omitted = everybody. */
  person_ids?: number[];
  note?: string;
  servings?: number | null;
}

export interface PlanEntryUpdate {
  day?: string;
  slot?: MealSlot;
  index?: number;
  title?: string;
  person_ids?: number[];
  note?: string;
  servings?: number | null;
}

export interface NeedUse {
  title: string;
  day: string;
  packs: number;
}

export interface StockHint {
  name: string;
  quantity: number;
}

export interface NeedItem {
  picnic_id: string;
  name: string;
  unit_quantity: string | null;
  image_url: string | null;
  price_cents: number | null;
  packs: number;
  needed: number;
  stock: number;
  in_cart: number;
  incoming: number;
  missing: number;
  uses: NeedUse[];
  similar_stock: StockHint[];
  /** An ingredient counted here was linked by the groomer, which asks to check it. */
  unsure: boolean;
  /** Rows already in `stock` that count as this product (REWE carrots for
   *  Picnic carrots): they explain the number, they do not add to it. */
  equivalent_stock: StockHint[];
}

export interface UnlinkedNeed {
  name: string;
  ingredient_ids: number[];
  amounts: string[];
  uses: NeedUse[];
  similar_stock: StockHint[];
  /** The groomer will still look for a product (one of the ingredients is
   *  `new`); false when it gave up or a person removed the product. */
  auto_pending: boolean;
}

export interface NeedsResponse {
  start: string;
  end: string;
  items: NeedItem[];
  unlinked: UnlinkedNeed[];
  entries: number;
  entries_without_dish: number;
  picnic_live: boolean;
  picnic_error: string | null;
}

export interface ToCartResponse {
  added: { picnic_id: string; count: number }[];
  failed: { picnic_id: string; error: string }[];
}

export interface LinkSuggestion {
  picnic_id: string;
  name: string;
  unit_quantity: string | null;
  image_url: string | null;
  price_cents: number | null;
  used_before: boolean;
}

export interface PlannerAssistantResponse {
  reply: string;
  added: number;
  removed: number;
  new_dishes: number;
  skipped: string[];
}

// ── Groomer ("Pflege") ────────────────────────────────────────────

export interface GroomLogEntry {
  id: number;
  /** UTC, ending in "Z". */
  created_at: string;
  /** Identifier, for the icon: entry_dish, ingredient_link, equivalent,
   *  inventory_name, inventory_categories. */
  kind: string;
  /** Identifier, not for display. */
  target: string;
  /** Display text, German. */
  summary: string;
  reason: string;
  status: "applied" | "suggested" | "undone" | "dismissed";
  /** The groomer was not sure: an applied change asks to be checked. */
  unsure: boolean;
  can_undo: boolean;
  can_accept: boolean;
}

export type GroomLogAction = "undo" | "accept" | "dismiss";

export interface GroomTaskResult {
  done: number;
  changed: number;
  suggested: number;
  more: boolean;
  /** German sentence, shown as it is. */
  error: string | null;
}

export interface GroomRun {
  started_at: string;
  /** null while the run is still going. */
  finished_at: string | null;
  /** German sentence, shown as it is. */
  error: string | null;
  /** Tasks that ran; a missing one did not run. Keys as in `backlog`. */
  tasks: Record<string, GroomTaskResult>;
  /** Enough Picnic searches for now: the rest of that work follows by itself. */
  picnic_waiting: boolean;
}

export interface GroomerStatus {
  enabled: boolean;
  /** There is a key for Claude; without one almost nothing happens by itself. */
  has_key: boolean;
  running: boolean;
  /** null before the first run since the add-on started. */
  last_run: GroomRun | null;
  /** What each task would look at now: unknown, entries, ingredients,
   *  equivalents, inventory. Above 0 is normal, not an error. */
  backlog: Record<string, number>;
  /** Log entries that wait for a person. */
  open: number;
}

export interface GroomerRunResponse {
  started: boolean;
  /** Only when not started; German, shown as it is. */
  message?: string;
}

// --- Assistant ---

export interface AssistantStatus {
  /** There is a key for Claude. */
  available: boolean;
  /** Why it is not available, as a sentence. */
  reason: string | null;
  picnic: boolean;
}

export interface ThreadSummary {
  id: number;
  title: string; // "" before the first question
  updated_at: string;
  running: boolean;
  pending_proposals: number;
}

export interface ThreadDetail {
  id: number;
  title: string;
  items: DisplayItem[];
  /** The answer on its way; its text comes from turnEventsUrl. */
  running_turn_id: number | null;
  /** Suggest a new conversation / this one takes no more questions. */
  long: boolean;
  closed: boolean;
}

/** What a conversation is made of, turn by turn (backend: transcript.display_items). */
export type DisplayItem = {
  turn_id: number;
  status: "running" | "done" | "stopped" | "failed" | "refused";
  cost_usd_micros: number;
} & (
  | { type: "question"; text: string; author: string }
  | { type: "tools"; labels: string[] }
  | { type: "notes"; notes: string[] }
  | { type: "answer" | "partial" | "error"; text: string }
  | { type: "proposal"; card: ProposalCard }
);

export type ProposalStatus =
  | "pending" | "running" | "done" | "partial" | "failed" | "dismissed" | "expired" | "superseded";

export interface ProposalResult {
  /** One per line of the card; `key` is what identifies that line. */
  lines: { key: string; ok: boolean; message: string }[];
  summary?: string;
  /** While the cart is being filled. */
  progress?: { done: number; total: number };
}

interface Proposal<Kind extends string, Payload> {
  id: number;
  kind: Kind;
  status: ProposalStatus;
  payload: Payload;
  result: ProposalResult | null;
  button: string;
}

export interface CartProposal {
  title: string;
  total_cents: number;
  rejected: { key: string; why: string }[];
  lines: {
    picnic_id: string;
    name: string;
    unit_quantity: string | null;
    count: number; // to be added to what is in the cart
    price_cents: number | null;
    available: boolean;
    in_cart_before: number | null; // null: nobody could tell
    reason: string;
  }[];
}

export interface PlanProposal {
  summary: string;
  entries: {
    day: string;
    slot: MealSlot;
    title: string;
    servings: number | null;
    person_names: string[];
    note: string;
  }[];
}

export interface StockProposal {
  summary: string;
  changes: {
    barcode: string;
    name: string;
    quantity_before: number;
    new_quantity: number;
    reason: string;
    restock_note: string | null;
  }[];
}

export interface RuleProposal {
  barcode: string;
  name: string;
  counts_note: string | null;
  min_quantity: number;
  target_quantity: number;
  before: { min_quantity: number; target_quantity: number } | null;
  reason: string;
  restock_note: string | null;
}

/** Something Claude suggests; it happens when a person taps the card. */
export type ProposalCard =
  | Proposal<"cart", CartProposal>
  | Proposal<"plan", PlanProposal>
  | Proposal<"stock", StockProposal>
  | Proposal<"rule", RuleProposal>;

/** The events of an answer on its way (backend: services/assistant/loop.py). */
export interface TurnEvents {
  status: { text: string };
  tool: { name: string; label: string; phase: "start" | "run" | "end"; detail?: string };
  text: { text: string }; // to be added
  reset: { text: string }; // to be put in place of all text so far
  proposal: ProposalCard;
  done: { status: DisplayItem["status"]; cost_usd_micros: number };
  error: { message: string; status: DisplayItem["status"]; cost_usd_micros: number };
}
export type TurnEvent = keyof TurnEvents;
