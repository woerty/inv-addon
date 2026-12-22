import { useCallback, useEffect, useMemo } from "react";
import type { PendingOrder } from "../types";
import { toDate } from "../utils/format";
import { loadPicnicStatusIfOlder, PICNIC_MAX_AGE_MS, PICNIC_REREAD_MS, usePicnicStatus } from "./usePicnic";
import { rereadCart, usePicnicCart } from "./usePicnicCart";
import { rereadOrders, usePicnicPendingOrders } from "./usePicnicOrders";
import { isVisible } from "./whileVisible";

/** Whether the card had something to say last time. Picnic takes seconds to
 *  answer: with this its place is kept meanwhile, or not. */
const REMEMBERED = "inventar.heute.lieferung";
const recall = (): boolean => {
  try {
    return localStorage.getItem(REMEMBERED) === "1";
  } catch {
    return false; // storage is switched off
  }
};
const remember = (shown: boolean): void => {
  try {
    if (shown) localStorage.setItem(REMEMBERED, "1");
    else localStorage.removeItem(REMEMBERED);
  } catch {
    // Then the card finds its place anew each time.
  }
};

const timesOf = (order: PendingOrder) => {
  const expected = order.eta_start !== null;
  return {
    /** Picnic's own estimate, on the day of the delivery. */
    expected,
    start: order.eta_start ?? order.slot_start,
    end: expected ? order.eta_end : order.slot_end,
  };
};

export interface NextDelivery extends ReturnType<typeof timesOf> {
  order: PendingOrder;
  /** The time is over; known answers may be hours old. */
  overdue: boolean;
  /** How many come after it. */
  more: number;
}

/** When it should be there at the latest, by the booked window and by Picnic's
 *  estimate. */
const endsOf = ({ slot_end, eta_end }: PendingOrder): number[] =>
  [slot_end, eta_end].flatMap((end) => (end === null ? [] : [toDate(end).getTime()]));

/** The next one, as far as known: not one of an earlier day, which is still
 *  in an answer from then. */
const nextOf = (orders: PendingOrder[], now: Date): NextDelivery | null => {
  const today = new Date(now).setHours(0, 0, 0, 0);
  const coming = orders.filter((order) => {
    const last = order.slot_end ?? order.eta_end;
    return last === null || toDate(last).getTime() >= today;
  });
  const [order] = coming;
  if (!order) return null;
  const ends = endsOf(order);
  return {
    order,
    ...timesOf(order),
    overdue: ends.length > 0 && Math.max(...ends) < now.getTime(),
    more: coming.length - 1,
  };
};

/** What the start page says about Picnic: the next delivery and the cart, both
 *  as the whole app knows them. They are read when the page opens or is brought
 *  back with answers older than five minutes. While it stays open: every half
 *  hour, and once when a delivery should have come. An answer from before today
 *  says nothing about today; it is not shown and read again. */
export function useDelivery(now: Date) {
  const day = new Date(now).setHours(0, 0, 0, 0);
  // Not one from later than now: the clock was set back.
  const holds = (askedAt: number) =>
    askedAt <= Date.now() && (askedAt >= day || now.getTime() - askedAt <= PICNIC_MAX_AGE_MS);

  const { status, failed, refetch: reloadStatus } = usePicnicStatus();
  const { last: lastOrders, askedAt: ordersAskedAt, error: ordersError, refetch: reloadOrders } =
    usePicnicPendingOrders();
  const { last: lastCart, askedAt: cartAskedAt, error: cartError, refetch: reloadCart } = usePicnicCart();
  const enabled = status?.enabled ?? false;

  const orders = holds(ordersAskedAt) ? lastOrders : null;
  const cart = holds(cartAskedAt) ? lastCart : null;
  const next = orders && nextOf(orders, now);
  const ordersFailed = ordersError !== null;
  const cartFailed = cartError !== null;

  // The last moment after which older orders are out of date: the day began,
  // or one of them should have arrived.
  const passed = (orders ?? []).flatMap(endsOf).filter((end) => end <= now.getTime());
  const ordersOld = ordersAskedAt < Math.max(day, ...passed);
  const cartOld = cartAskedAt < day;
  useEffect(() => {
    if (!isVisible()) return;
    if (!enabled) {
      loadPicnicStatusIfOlder(PICNIC_REREAD_MS);
      return;
    }
    rereadOrders(ordersOld ? PICNIC_MAX_AGE_MS : PICNIC_REREAD_MS);
    rereadCart(cartOld ? PICNIC_MAX_AGE_MS : PICNIC_REREAD_MS);
  }, [now, enabled, ordersOld, cartOld]);

  const says = enabled
    ? next !== null || (cart?.total_items ?? 0) > 0 || ordersFailed || cartFailed
    : failed;
  /** Nothing is on its way any more that could change that. */
  const settled = status !== null && (!enabled || ((orders !== null || ordersFailed) && (cart !== null || cartFailed)));

  const recalled = useMemo(recall, [day]); // a new day places the cards anew
  const sure = settled && !failed && !ordersFailed && !cartFailed;
  useEffect(() => {
    if (sure) remember(says);
  }, [sure, says]);

  const refresh = useCallback(
    async () => (enabled ? reloadOrders() : undefined),
    [enabled, reloadOrders]
  );

  return {
    /** There is something to say, or most likely will be. */
    wanted: says || (recalled && !settled),
    settled,
    enabled,
    needsLogin: status?.needs_login ?? false,
    /** Whether Picnic is set up could not be read. */
    statusFailed: failed && !enabled,
    reloadStatus,
    /** null: not known, or not any more. */
    orders,
    next,
    /** The newest read failed; what is known is the state before. */
    ordersFailed,
    reloadOrders,
    cart,
    cartFailed,
    reloadCart,
    refresh,
  };
}
