import { getCart, cartAdd, cartRemove, cartClear, setDeliverySlot } from "../api/client";
import { isRefusal } from "../utils/format";
import { createKeptState } from "./keptState";
import { ANSWER_LIMIT_MS, createSharedData, noAnswer, withLimit } from "./sharedData";
import { noticeLogout, PICNIC_MAX_AGE_MS, PICNIC_REREAD_MS } from "./usePicnic";

// One cart for the whole app: the badge in the navigation, the start page and
// the shopping pages. Every answer costs a request to Picnic, so nobody loads
// it on mount; useBadgeLoading (hooks/useNavBadges.ts) decides when.
const cartData = createSharedData(() => noticeLogout(getCart()), "Der Warenkorb ließ sich nicht laden.");

/** Read the cart unless the known one is younger than five minutes. */
export const loadCartIfOld = () => cartData.loadIfOlder(PICNIC_MAX_AGE_MS, { byAge: true });

/** The same where it is worked with: also when something may have changed it. */
export const loadCartIfChanged = () => cartData.loadIfOlder(PICNIC_MAX_AGE_MS);

/** For a page that stays open. */
export const rereadCart = (maxAge: number) =>
  cartData.loadIfOlder(maxAge, { byAge: true, retryAfter: PICNIC_REREAD_MS });

/** The cart on screen may not even be the right one any more (after a login):
 *  drop it and read it again. */
export const forgetCart = () => cartData.reload(true);

/** Goes up whenever the cart changed or may have, as far as this app knows.
 *  Whoever shows something counted from the cart remembers it and counts again
 *  when it is another one. */
export const cartRevision = cartData.revision;

/** Lets the backend fill the cart: every call that is meant to goes through
 *  here, so that no order slips in between. `steps` is how many products it
 *  asks Picnic for, one after the other, with 2.5 s and more between them.
 *  When this answers, the known cart is the new one. `check` is the last look
 *  before the request: nothing of ours runs in between, and when it throws,
 *  nothing is sent. */
export const fillCart = <R>(
  steps: number,
  request: () => Promise<R>,
  filled: (result: R) => boolean,
  check?: () => Promise<void>
) => cartData.fill(request, ANSWER_LIMIT_MS + steps * 5_000, filled, check);

/** Something may have changed the cart: it is read again before a page of
 *  "Einkauf" shows it. */
export const cartMayHaveChanged = cartData.expire;

/** Calls of `mayFillCart` without an answer, and how many there ever were. */
const stockChanges = new Set<Promise<unknown>>();
let stockChangesBegun = 0;

/** For what can lower a stock, so that the backend may restock. It goes out at
 *  once, whatever happens to the cart: a scan must never wait or get lost. An
 *  order that such a restock slips into is refused by the backend. */
export const mayFillCart = async <R>(request: Promise<R>): Promise<R> => {
  const settled: Promise<unknown> = withLimit(request, ANSWER_LIMIT_MS, noAnswer())
    .catch(() => undefined)
    .then(() => stockChanges.delete(settled));
  stockChanges.add(settled);
  stockChangesBegun += 1;
  try {
    const result = await request;
    cartMayHaveChanged();
    return result;
  } catch (e) {
    if (!isRefusal(e)) cartMayHaveChanged();
    throw e;
  }
};

const waitingForScans = createKeptState(false);
/** `betweenStockChanges` waits for a scan right now. */
export const useWaitingForScans = waitingForScans.use;

/** For a count that something is bought by: while a scan is under way, the
 *  backend may be about to buy the same. So it waits until none is left (no
 *  longer than `ANSWER_LIMIT_MS` for each) and counts again when one began
 *  meanwhile. */
export const betweenStockChanges = async <R>(count: () => Promise<R>): Promise<R> => {
  for (;;) {
    waitingForScans.set(() => stockChanges.size > 0);
    while (stockChanges.size > 0) await Promise.all(stockChanges);
    waitingForScans.set(() => false);
    const begun = stockChangesBegun;
    const counted = await count();
    if (begun === stockChangesBegun) return counted;
  }
};

const add = (picnicId: string, count = 1) => cartData.change(() => cartAdd(picnicId, count));
const remove = (picnicId: string, count = 1) => cartData.change(() => cartRemove(picnicId, count));
const clear = () => cartData.change(cartClear);
export const chooseSlot = (slotId: string) => cartData.change(() => setDeliverySlot(slotId));

/** The cart to be ordered: read anew after every change that still waits. */
export const cartToOrder = cartData.readInTurn;

/** Runs an order: no change to the cart starts before it is over. */
export const orderCart = cartData.use;

/** The shared cart and its changes. Mounting it costs no request. */
export function usePicnicCart() {
  const { data: cart, last, askedAt, error, pending, filling } = cartData.useData();
  return {
    cart,
    /** The last one that could be read, and when it was asked for: for what
     *  shows it after a failure and says how old it is. */
    last,
    askedAt,
    loading: cart === null && error === null,
    error,
    /** Changes are on their way: what is shown is not what it will be. */
    changing: pending > 0,
    /** The backend is putting something into it. */
    filling: filling > 0,
    /** See `cartRevision`. */
    revision: cartRevision(),
    refetch: cartData.load,
    add,
    remove,
    clear,
  };
}
