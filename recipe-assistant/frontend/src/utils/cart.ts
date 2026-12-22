import type { Cart, CartItem } from "../types";
import { isUndeliverable } from "./format";

/** What the articles cost that can be delivered. */
export const cartCents = (cart: Cart): number =>
  cart.items.reduce((sum, item) => sum + (isUndeliverable(item.price_cents) ? 0 : (item.total_price_cents ?? 0)), 0);

/** Articles that Picnic cannot deliver in the chosen slot. */
export const undeliverableItems = (cart: Cart): CartItem[] =>
  cart.items.filter((item) => isUndeliverable(item.price_cents));

/** How many of each product, by picnic_id. */
export const cartCounts = (cart: Cart | null): Record<string, number> => {
  const counts: Record<string, number> = {};
  for (const { picnic_id, quantity } of cart?.items ?? []) counts[picnic_id] = (counts[picnic_id] ?? 0) + quantity;
  return counts;
};
