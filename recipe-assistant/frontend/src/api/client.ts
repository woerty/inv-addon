import type {
  InventoryItem,
  StorageLocation,
  Recipe,
  ChatMessage,
  Person,
  CatFood,
  CatFeeding,
  CatsStatus,
  PicnicStatus,
  PicnicLoginStartStatus,
  PicnicLoginChannel,
  ImportFetchResponse,
  ImportDecision,
  ImportCommitResponse,
  PicnicSearchResult,
  Cart,
  DeliverySlotsResponse,
  OrderPlacedResult,
  PendingOrdersResponse,
  OffersResponse,
  ProductDetail,
  TrackedProduct,
  TrackedProductCreate,
  TrackedProductUpdate,
  ReconcileResult,
  ResolvePreview,
  PromoteBarcodeResponse,
  DashboardSummary,
  DashboardProductDetail,
  Dish,
  DishInput,
  PlanEntry,
  PlanEntryInput,
  PlanEntryUpdate,
  NeedsResponse,
  ToCartResponse,
  LinkSuggestion,
  PlannerAssistantResponse,
  GroomerStatus,
  GroomerRunResponse,
  GroomLogEntry,
  GroomLogAction,
} from "../types";

const basePath = new URL(document.baseURI).pathname.replace(/\/$/, "");
const BASE = `${basePath}/api`;

/** What request() throws. */
export class RequestError extends Error {
  /** The add-on's HTTP status; null when it gave no answer: whether it did what
   *  it was asked, nobody knows. */
  status: number | null;

  constructor(message: string, status: number | null) {
    super(message);
    this.status = status;
  }
}

/** Codes the add-on sends where people should read a sentence. */
const SENTENCES: Record<string, string> = {
  picnic_not_configured: "Picnic ist nicht eingerichtet.",
  picnic_reauth_required: "Picnic ist nicht angemeldet. Bitte auf der Picnic-Seite neu anmelden.",
};

async function request<T>(
  path: string,
  options?: RequestInit
): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`${BASE}${path}`, {
      headers: { "Content-Type": "application/json" },
      ...options,
    });
  } catch (e) {
    throw new RequestError(`Netzwerkfehler: Server nicht erreichbar (${path})`, null);
  }
  if (!response.ok) {
    const error = await response.json().catch(() => null);
    const rawDetail = error?.detail ?? error?.message;
    let detail: string;
    if (typeof rawDetail === "string") {
      detail = rawDetail;
    } else if (rawDetail && typeof rawDetail === "object") {
      // FastAPI HTTPException(detail={...}) returns a structured object.
      // Prefer a known "error" token, otherwise fall back to JSON.
      detail = rawDetail.error || rawDetail.message || JSON.stringify(rawDetail);
    } else {
      detail = `HTTP ${response.status}: ${response.statusText}`;
    }
    // Home Assistant stands in between: its gateway errors come without a detail.
    const unanswered = !rawDetail && [502, 503, 504].includes(response.status);
    throw new RequestError(SENTENCES[detail] ?? detail, unanswered ? null : response.status);
  }
  try {
    return await response.json();
  } catch (e) {
    throw new RequestError(`Netzwerkfehler: Antwort abgebrochen (${path})`, null);
  }
}

// Inventory
export const getInventory = (search?: string, sortBy?: string, order?: string) => {
  const params = new URLSearchParams();
  if (search) params.set("search", search);
  if (sortBy) params.set("sort_by", sortBy);
  if (order) params.set("order", order);
  const qs = params.toString();
  return request<InventoryItem[]>(`/inventory/${qs ? `?${qs}` : ""}`);
};

export const addItemByBarcode = (barcode: string, storageLocation?: string, expirationDate?: string) =>
  request<{ message: string }>("/inventory/barcode", {
    method: "POST",
    body: JSON.stringify({
      barcode,
      storage_location: storageLocation || null,
      expiration_date: expirationDate || null,
    }),
  });

export const removeItemByBarcode = (barcode: string) =>
  request<{ message: string }>("/inventory/remove", {
    method: "POST",
    body: JSON.stringify({ barcode }),
  });

export const updateItem = (barcode: string, data: {
  quantity?: number;
  storage_location?: string;
  expiration_date?: string;
  include_in_sheet?: boolean;
}) =>
  request<{ message: string }>(`/inventory/${barcode}`, {
    method: "PUT",
    body: JSON.stringify(data),
  });

export const createCustomProduct = (data: {
  name: string;
  category?: string;
  storage_location?: string;
  quantity?: number;
}) =>
  request<InventoryItem>("/inventory/custom", {
    method: "POST",
    body: JSON.stringify(data),
  });

export const barcodeSheetUrl = () => `${BASE}/inventory/barcode-sheet.pdf`;

export const deleteItem = (barcode: string) =>
  request<{ message: string }>(`/inventory/${barcode}`, { method: "DELETE" });

export const relookupBarcode = (barcode: string) =>
  request<{ message: string; updated: boolean }>(`/inventory/relookup/${barcode}`, { method: "POST" });

export const relookupAllUnknown = () =>
  request<{ message: string; updated: number }>("/inventory/relookup-all", { method: "POST" });

export const backfillImages = () =>
  request<{ message: string; updated: number; diagnostics?: Record<string, number> }>("/inventory/backfill-images", { method: "POST" });

export const exportData = async (): Promise<Blob> => {
  const response = await fetch(`${BASE}/inventory/export`);
  if (!response.ok) throw new Error("Export fehlgeschlagen");
  return response.blob();
};

export const importData = async (file: File): Promise<{ message: string }> => {
  const formData = new FormData();
  formData.append("file", file);
  const response = await fetch(`${BASE}/inventory/import`, {
    method: "POST",
    body: formData,
  });
  if (!response.ok) {
    const error = await response.json().catch(() => null);
    throw new Error(error?.detail || "Import fehlgeschlagen");
  }
  return response.json();
};

// Storage Locations
export const getStorageLocations = () =>
  request<StorageLocation[]>("/storage-locations/");

export const createStorageLocation = (name: string) =>
  request<StorageLocation>("/storage-locations/", {
    method: "POST",
    body: JSON.stringify({ location_name: name }),
  });

export const deleteStorageLocation = (id: number) =>
  request<{ message: string }>(`/storage-locations/${id}`, { method: "DELETE" });

// Persons
export const getPersons = () =>
  request<Person[]>("/persons/");

export const createPerson = (name: string, preferences: string = "") =>
  request<Person>("/persons/", {
    method: "POST",
    body: JSON.stringify({ name, preferences }),
  });

export const updatePerson = (id: number, data: { name?: string; preferences?: string }) =>
  request<Person>(`/persons/${id}`, {
    method: "PUT",
    body: JSON.stringify(data),
  });

export const deletePerson = (id: number) =>
  request<{ message: string }>(`/persons/${id}`, { method: "DELETE" });

// Cats
export const getCatsStatus = () => request<CatsStatus>("/cats/status");

export const getCatFeedings = (limit = 100) =>
  request<CatFeeding[]>(`/cats/feedings?limit=${limit}`);

export const createCatFeeding = (data: { food_id: number; amount: number; fed_at?: string }) =>
  request<CatFeeding>("/cats/feedings", { method: "POST", body: JSON.stringify(data) });

export const deleteCatFeeding = (id: number) =>
  request<{ message: string }>(`/cats/feedings/${id}`, { method: "DELETE" });

type CatFoodInput = Omit<CatFood, "id">;

export const createCatFood = (data: CatFoodInput) =>
  request<CatFood>("/cats/foods", { method: "POST", body: JSON.stringify(data) });

export const updateCatFood = (id: number, data: CatFoodInput) =>
  request<CatFood>(`/cats/foods/${id}`, { method: "PUT", body: JSON.stringify(data) });

export const deleteCatFood = (id: number) =>
  request<{ message: string }>(`/cats/foods/${id}`, { method: "DELETE" });

// Assistant
export const getRecipeSuggestions = (personIds?: number[]) => {
  const params = personIds?.length ? `?person_ids=${personIds.join(",")}` : "";
  return request<{ recipes: Recipe[] }>(`/assistant/recipes${params}`);
};

export const generateRecipeImage = (name: string) =>
  request<{ image_url: string | null }>("/assistant/recipe-image", {
    method: "POST",
    body: JSON.stringify({ name, generate_image: true }),
  });

export const sendChatMessage = (message: string, sessionId: string, useIngredients: boolean) =>
  request<{ response: string; session_id: string }>("/assistant/chat", {
    method: "POST",
    body: JSON.stringify({ message, session_id: sessionId, use_ingredients: useIngredients }),
  });

export const clearChat = (sessionId: string) =>
  request<{ message: string }>(`/assistant/chat/clear/${sessionId}`, { method: "POST" });

export const getChatHistory = (sessionId: string) =>
  request<{ messages: ChatMessage[]; session_id: string }>(
    `/assistant/chat/history/${sessionId}`
  );

// Picnic
export const getPicnicStatus = () =>
  request<PicnicStatus>("/picnic/status");

export const fetchPicnicImport = () =>
  request<ImportFetchResponse>("/picnic/import/fetch", { method: "POST" });

export const commitPicnicImport = (delivery_id: string, decisions: ImportDecision[]) =>
  request<ImportCommitResponse>("/picnic/import/commit", {
    method: "POST",
    body: JSON.stringify({ delivery_id, decisions }),
  });

export const searchPicnic = (q: string) =>
  request<{ results: PicnicSearchResult[] }>(`/picnic/search?q=${encodeURIComponent(q)}`);

export const getCart = () =>
  request<Cart>("/picnic/cart");

export const cartAdd = (picnic_id: string, count: number = 1) =>
  request<Cart>("/picnic/cart/add", {
    method: "POST",
    body: JSON.stringify({ picnic_id, count }),
  });

export const cartRemove = (picnic_id: string, count: number = 1) =>
  request<Cart>("/picnic/cart/remove", {
    method: "POST",
    body: JSON.stringify({ picnic_id, count }),
  });

export const cartClear = () =>
  request<Cart>("/picnic/cart/clear", { method: "POST" });

export const getDeliverySlots = () =>
  request<DeliverySlotsResponse>("/picnic/cart/delivery-slots");

export const setDeliverySlot = (slot_id: string) =>
  request<Cart>("/picnic/cart/slot", {
    method: "POST",
    body: JSON.stringify({ slot_id }),
  });

export const checkout = () =>
  request<OrderPlacedResult>("/picnic/cart/checkout", { method: "POST" });

export const getPendingOrders = () =>
  request<PendingOrdersResponse>("/picnic/orders/pending");

export const getProductDetail = (picnicId: string) =>
  request<ProductDetail>(`/picnic/products/${encodeURIComponent(picnicId)}`);

export const getOffers = () =>
  request<OffersResponse>("/picnic/offers");


export const startPicnicLogin = () =>
  request<{ status: PicnicLoginStartStatus }>("/picnic/login/start", { method: "POST" });

export const sendPicnicLoginCode = (channel: PicnicLoginChannel) =>
  request<{ status: "sent" }>("/picnic/login/send-code", {
    method: "POST",
    body: JSON.stringify({ channel }),
  });

export const verifyPicnicLoginCode = (code: string) =>
  request<{ status: "ok" }>("/picnic/login/verify", {
    method: "POST",
    body: JSON.stringify({ code }),
  });

// Tracked products (auto-restock)
export const listTrackedProducts = () =>
  request<TrackedProduct[]>("/tracked-products");

export const createTrackedProduct = (data: TrackedProductCreate) =>
  request<TrackedProduct>("/tracked-products", {
    method: "POST",
    body: JSON.stringify(data),
  });

export const updateTrackedProduct = (
  barcode: string,
  data: TrackedProductUpdate
) =>
  request<TrackedProduct>(`/tracked-products/${encodeURIComponent(barcode)}`, {
    method: "PATCH",
    body: JSON.stringify(data),
  });

export const deleteTrackedProduct = (barcode: string) =>
  request<{ message: string }>(
    `/tracked-products/${encodeURIComponent(barcode)}`,
    { method: "DELETE" }
  );

export const reconcileTrackedProducts = () =>
  request<ReconcileResult>("/tracked-products/reconcile", { method: "POST" });

export const resolveTrackedProductPreview = (barcode: string) =>
  request<ResolvePreview>("/tracked-products/resolve-preview", {
    method: "POST",
    body: JSON.stringify({ barcode }),
  });

export const promoteTrackedProductBarcode = (
  synthBarcode: string,
  newBarcode: string
) =>
  request<PromoteBarcodeResponse>(
    `/tracked-products/${encodeURIComponent(synthBarcode)}/promote-barcode`,
    {
      method: "POST",
      body: JSON.stringify({ new_barcode: newBarcode }),
    }
  );

// Dashboard
export const getDashboardSummary = (days: number = 30) =>
  request<DashboardSummary>(`/dashboard/summary?days=${days}`);

export const getDashboardProductDetail = (barcode: string, days: number = 30) =>
  request<DashboardProductDetail>(`/dashboard/product/${encodeURIComponent(barcode)}?days=${days}`);

export const togglePin = (barcode: string) =>
  request<{ barcode: string; is_pinned: boolean }>(`/dashboard/pin/${encodeURIComponent(barcode)}`, {
    method: "PATCH",
  });

// Meal planner
export const getDishes = () => request<Dish[]>("/planner/dishes");

export const getDish = (id: number) => request<Dish>(`/planner/dishes/${id}`);

export const createDish = (data: DishInput) =>
  request<Dish>("/planner/dishes", { method: "POST", body: JSON.stringify(data) });

export const updateDish = (id: number, data: DishInput) =>
  request<Dish>(`/planner/dishes/${id}`, { method: "PUT", body: JSON.stringify(data) });

export const deleteDish = (id: number) =>
  request<{ message: string }>(`/planner/dishes/${id}`, { method: "DELETE" });

export const getPlan = (start: string, end: string) =>
  request<PlanEntry[]>(`/planner/plan?start=${start}&end=${end}`);

export const createPlanEntry = (data: PlanEntryInput) =>
  request<PlanEntry>("/planner/plan/entries", { method: "POST", body: JSON.stringify(data) });

export const updatePlanEntry = (id: number, data: PlanEntryUpdate) =>
  request<PlanEntry>(`/planner/plan/entries/${id}`, { method: "PUT", body: JSON.stringify(data) });

export const copyPlanEntry = (id: number, day: string, slot: string) =>
  request<PlanEntry>(`/planner/plan/entries/${id}/copy`, {
    method: "POST",
    body: JSON.stringify({ day, slot }),
  });

export const deletePlanEntry = (id: number) =>
  request<{ message: string }>(`/planner/plan/entries/${id}`, { method: "DELETE" });

/** Accept the listed proposals, or all in the range when `ids` is omitted. */
export const acceptProposals = (start: string, end: string, ids?: number[]) =>
  request<{ accepted: number }>("/planner/plan/proposals/accept", {
    method: "POST",
    body: JSON.stringify({ start, end, ids }),
  });

export const discardProposals = (start: string, end: string, ids?: number[]) =>
  request<{ discarded: number }>("/planner/plan/proposals/discard", {
    method: "POST",
    body: JSON.stringify({ start, end, ids }),
  });

export const getNeeds = (start: string, end: string, includeProposed: boolean) =>
  request<NeedsResponse>(
    `/planner/needs?start=${start}&end=${end}&include_proposed=${includeProposed}`
  );

export const needsToCart = (items: { picnic_id: string; count: number }[]) =>
  request<ToCartResponse>("/planner/needs/to-cart", {
    method: "POST",
    body: JSON.stringify({ items }),
  });

export const getLinkSuggestions = (name: string) =>
  request<LinkSuggestion[]>(`/planner/link-suggestions?name=${encodeURIComponent(name)}`);

export const linkIngredient = (
  id: number,
  data: { picnic_id: string | null; picnic_name?: string | null; packs?: number; same_name?: boolean }
) =>
  request<{ changed: number }>(`/planner/ingredients/${id}/link`, {
    method: "PUT",
    body: JSON.stringify(data),
  });

export const askPlanner = (
  start: string,
  end: string,
  message: string,
  history: { role: "user" | "assistant"; content: string }[]
) =>
  request<PlannerAssistantResponse>("/planner/assistant", {
    method: "POST",
    body: JSON.stringify({ start, end, message, history }),
  });

// Groomer ("Pflege")
export const getGroomerStatus = () => request<GroomerStatus>("/groomer/status");

/** A run by hand, in the background; follow it through getGroomerStatus. */
export const runGroomer = () => request<GroomerRunResponse>("/groomer/run", { method: "POST" });

/** Newest first; `open` keeps only what still waits for a person. */
export const getGroomLog = ({
  open = false,
  limit = 50,
  offset = 0,
}: { open?: boolean; limit?: number; offset?: number } = {}) =>
  request<GroomLogEntry[]>(`/groomer/log?open=${open}&limit=${limit}&offset=${offset}`);

/** Returns the entry with its new status; a conflict throws its German sentence. */
export const groomLogAction = (id: number, action: GroomLogAction) =>
  request<GroomLogEntry>(`/groomer/log/${id}/${action}`, { method: "POST" });
