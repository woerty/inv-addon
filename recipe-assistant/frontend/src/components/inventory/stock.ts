// What the stock page shows, and in which order. Pure functions.
import type { InventoryItem, TrackedProduct } from "../../types";
import { formatDate, formatDayMonth, toDate } from "../../utils/format";

/** The name of an article no barcode database knows. */
export const UNKNOWN_NAME = "Unbekanntes Produkt";

export const SORTS = {
  name: "Name",
  menge: "Menge (wenigste zuerst)",
  neu: "Zuletzt hinzugefügt",
  ablauf: "Ablaufdatum",
} as const;
export type Sort = keyof typeof SORTS;

/** What is chosen on the page; "" for no choice. */
export interface View {
  place: string;
  category: string;
  search: string;
  sort: Sort;
  hideEmpty: boolean;
}

export const isSort = (value: string | null): value is Sort => value !== null && value in SORTS;

const collator = new Intl.Collator("de", { sensitivity: "base", numeric: true });
export const byText = collator.compare;

const lower = (text: string) => text.toLocaleLowerCase("de");

/** The articles that pass, in order. `held` are amounts from before they were
 *  changed here: a row must not jump away under the finger. */
export const viewOf = (
  items: InventoryItem[],
  { place, category, search, sort, hideEmpty }: View,
  held: ReadonlyMap<string, number>
): InventoryItem[] => {
  const amount = (item: InventoryItem) => held.get(item.barcode) ?? item.quantity;
  const words = lower(search).split(/\s+/).filter(Boolean);
  const order: Record<Sort, (a: InventoryItem, b: InventoryItem) => number> = {
    name: () => 0,
    menge: (a, b) => amount(a) - amount(b),
    neu: (a, b) => b.added_date.localeCompare(a.added_date),
    // Without a date last.
    ablauf: (a, b) => (a.expiration_date ?? "9999").localeCompare(b.expiration_date ?? "9999"),
  };
  return items
    .filter((item) => {
      if (place && item.storage_location?.name !== place) return false;
      if (category && item.category !== category) return false;
      if (hideEmpty && amount(item) === 0) return false;
      if (words.length === 0) return true;
      const text = lower(`${item.name} ${item.category} ${item.barcode}`);
      return words.every((word) => text.includes(word));
    })
    .sort((a, b) => order[sort](a, b) || byText(a.name, b.name) || a.id - b.id);
};

/** The categories, the most frequent first. */
export const categoriesOf = (items: InventoryItem[]): string[] => {
  const counts = new Map<string, number>();
  for (const { category } of items) if (category) counts.set(category, (counts.get(category) ?? 0) + 1);
  return [...counts.keys()].sort((a, b) => counts.get(b)! - counts.get(a)! || byText(a, b));
};

export const placesOf = (items: InventoryItem[]): string[] =>
  [...new Set(items.flatMap(({ storage_location }) => storage_location?.name ?? []))].sort(byText);

const SOON_DAYS = 3;
const DAY_MS = 24 * 60 * 60_000;

/** What to say about the expiry date; `color` when it is time to act. Nothing
 *  is urgent about an article that is used up. */
export const expiryOf = (
  date: string | null,
  amount: number,
  today: string
): { text: string; color?: "error" | "warning" } | null => {
  if (!date) return null;
  const days = Math.round((toDate(date).getTime() - toDate(today).getTime()) / DAY_MS);
  if (amount > 0 && days < 0) return { text: `abgelaufen am ${formatDate(date)}`, color: "error" };
  if (amount > 0 && days <= SOON_DAYS) return { text: `läuft ab am ${formatDayMonth(date)}`, color: "warning" };
  return { text: `bis ${formatDate(date)}` };
};

/** Category, or what helps to find out what an unknown article is. */
export const kindOf = ({ name, category, barcode }: InventoryItem): string =>
  name === UNKNOWN_NAME ? `Unbekannt · Barcode ${barcode}` : category;

/** OpenFoodFacts serves 100/200/400 px variants; a row shows 48 px. */
export const thumbnailUrl = (url: string | null): string | null =>
  url && /open(food|beauty)facts\.org/.test(url) ? url.replace(/\.400\.jpg$/, ".100.jpg") : url;

/** What a row of the list or the table needs. */
export interface RowProps {
  item: InventoryItem;
  /** The amount shown: a new one is there before it is saved. */
  amount: number;
  /** The amount from before it was changed in this view: what stands in the
   *  row by it does not come and go under the finger. */
  before: number;
  tracked: TrackedProduct | undefined;
  /** How many are on their way from Picnic. */
  onOrder: number;
  /** "YYYY-MM-DD" */
  today: string;
  onAmount: (item: InventoryItem, amount: number) => void;
  onOpen: (item: InventoryItem) => void;
}
