import { getPendingOrders, getRecentOrders } from "../api/client";
import type { PendingOrder } from "../types";
import { createSharedData } from "./sharedData";
import { noticeLogout, PICNIC_MAX_AGE_MS, PICNIC_REREAD_MS, usePicnicStatus } from "./usePicnic";
import { useOnLook } from "./whileVisible";

interface OpenOrders {
  /** The soonest first. */
  orders: PendingOrder[];
  /** How many of each product are on their way, by picnic_id. */
  quantityMap: Record<string, number>;
}

const readOrders = async (): Promise<OpenOrders> => {
  const { orders } = await noticeLogout(getPendingOrders());
  const quantityMap: Record<string, number> = {};
  for (const { picnic_id, quantity } of orders.flatMap((order) => order.items)) {
    quantityMap[picnic_id] = (quantityMap[picnic_id] ?? 0) + quantity;
  }
  return { orders, quantityMap };
};

// Shared like the cart: the start page, the stock list and three shopping
// pages show the open orders, and each answer costs Picnic several requests.
const ordersData = createSharedData(readOrders, "Die Bestellungen ließen sich nicht laden.");

const NO_ORDERS: PendingOrder[] = [];
const NO_QUANTITIES: Record<string, number> = {};

/** After an order the list that was on screen misses it; after a login it may
 *  be another account's: drop it and read it again. */
export const forgetOrders = () => ordersData.reload(true);

const loadIfOld = () => ordersData.loadIfOlder(PICNIC_MAX_AGE_MS);
const askNobody = () => undefined;

/** For a page that stays open. */
export const rereadOrders = (maxAge: number) =>
  ordersData.loadIfOlder(maxAge, { retryAfter: PICNIC_REREAD_MS });

const DELIVERED_SHOWN = 3;
const deliveredData = createSharedData(
  async () => (await noticeLogout(getRecentOrders(DELIVERED_SHOWN))).orders.filter((order) => order.delivered_at),
  "Die letzten Lieferungen ließen sich nicht laden."
);
const loadDeliveredIfOld = () => deliveredData.loadIfOlder(PICNIC_MAX_AGE_MS);

/** The last delivered orders, the newest first; for a page behind the login. */
export function usePicnicDelivered() {
  const { data, error } = deliveredData.useData();
  useOnLook(loadDeliveredIfOld);
  return { orders: data, error, refetch: deliveredData.load };
}

/** The open orders, not older than five minutes when a page opens or is
 *  brought back to the front. */
export function usePicnicPendingOrders() {
  const { status } = usePicnicStatus();
  const { data, last, askedAt, error } = ordersData.useData();
  const enabled = status?.enabled ?? false;

  useOnLook(enabled ? loadIfOld : askNobody);

  return {
    orders: data?.orders ?? NO_ORDERS,
    quantityMap: data?.quantityMap ?? NO_QUANTITIES,
    /** The last ones that could be read, and when they were asked for: for
     *  what shows them after a failure and says how old they are. */
    last: last?.orders ?? null,
    askedAt,
    loading: data === null && error === null,
    error,
    refetch: ordersData.load,
  };
}
