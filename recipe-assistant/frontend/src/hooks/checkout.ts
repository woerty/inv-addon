import { checkout } from "../api/client";
import type { OrderShown } from "../types";
import { isRefusal, ReasonedError } from "../utils/format";
import { createKeptState } from "./keptState";
import { orderCart } from "./usePicnicCart";
import { forgetOrders } from "./usePicnicOrders";

/** The backend waits for Picnic's confirmation, half a minute and more. */
const ORDER_LIMIT_MS = 120_000;

// Outside of the page: the answer may come when the person has left it.
const ordering = createKeptState(false);

/** An order is on its way. */
export const useOrdering = ordering.use;

/** Nobody knows whether an order arrived. Stays until the person closes it,
 *  whatever becomes of later orders. */
export const unclearOrder = createKeptState(false);
/** Why the last order was refused, when the person had left the page by then;
 *  until they close it or order again. */
export const refusedOrder = createKeptState<string | null>(null);

/** Refused because the cart is not the one that was shown any more. */
export const isCartChanged = (e: unknown) => e instanceof ReasonedError && e.code === "cart_changed";

/** Orders the cart as it was `shown`. Rejects with the reason when it clearly
 *  did not happen. Without a clear answer, or when Picnic took the order without
 *  confirming it, it is "unclear": the app warns, and cart and orders are read
 *  anew, so nobody orders the same again by mistake.
 *  "under way" when the last order isn't through yet: then this one is none. */
export async function placeOrder(shown: OrderShown): Promise<"placed" | "unclear" | "under way"> {
  if (ordering.get()) return "under way";
  ordering.set(() => true);
  refusedOrder.set(() => null);
  let confirmed = false;
  try {
    confirmed = (await orderCart(() => checkout(shown), ORDER_LIMIT_MS)).status === "FINISHED";
  } catch (e) {
    if (isRefusal(e)) throw e;
  } finally {
    ordering.set(() => false);
  }
  if (!confirmed) unclearOrder.set(() => true);
  void forgetOrders();
  return confirmed ? "placed" : "unclear";
}
