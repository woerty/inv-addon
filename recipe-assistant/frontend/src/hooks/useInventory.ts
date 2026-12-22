import { useCallback, useEffect, useRef, useState } from "react";
import type { InventoryItem } from "../types";
import {
  getInventory,
  updateItem,
  deleteItem,
  addItemByBarcode,
  removeItemByBarcode,
  createCustomProduct,
} from "../api/client";
import { errorText, ReasonedError } from "../utils/format";
import { ANSWER_LIMIT_MS, noAnswer, withLimit } from "./sharedData";
import { mayFillCart } from "./usePicnicCart";
import { OWN_LIMIT_MS } from "./useRead";

// focus + visibilitychange usually fire together; one fetch is enough.
const REFETCH_COALESCE_MS = 2000;

const sameItem = (a: InventoryItem, b: InventoryItem) =>
  a.id === b.id &&
  a.barcode === b.barcode &&
  a.name === b.name &&
  a.quantity === b.quantity &&
  a.category === b.category &&
  a.storage_location?.id === b.storage_location?.id &&
  a.storage_location?.name === b.storage_location?.name &&
  a.expiration_date === b.expiration_date &&
  a.image_url === b.image_url &&
  a.include_in_sheet === b.include_in_sheet &&
  a.added_date === b.added_date &&
  a.updated_date === b.updated_date;

/** Reuse the previous object for every unchanged item so memoized rows skip
 *  re-rendering after a refetch; keep the old array if nothing changed. */
function reconcile(prev: InventoryItem[], next: InventoryItem[]): InventoryItem[] {
  const prevById = new Map(prev.map((i) => [i.id, i]));
  let changed = prev.length !== next.length;
  const merged = next.map((item, idx) => {
    const old = prevById.get(item.id);
    if (old && sameItem(old, item)) {
      if (prev[idx] !== old) changed = true;
      return old;
    }
    changed = true;
    return item;
  });
  return changed ? merged : prev;
}

/** The stock was no longer the amount the person saw; nothing was changed. */
export const isQuantityChanged = (e: unknown) => e instanceof ReasonedError && e.code === "quantity_changed";

export function useInventory() {
  const [items, setItems] = useState<InventoryItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const lastFetchRef = useRef(0);
  const turnRef = useRef(0);
  const newestRef = useRef<Promise<void>>(Promise.resolve());

  /** Never rejects; done when the newest read is. An older answer that comes
   *  in late is dropped: it is from before the last change. */
  const fetch = useCallback((): Promise<void> => {
    const turn = ++turnRef.current;
    lastFetchRef.current = Date.now();
    setLoading(true);
    setError(null);
    const read = withLimit(getInventory(), OWN_LIMIT_MS, noAnswer()).then(
      (data) => {
        if (turn !== turnRef.current) return newestRef.current;
        setItems((prev) => reconcile(prev, data));
        setLoading(false);
      },
      (e) => {
        if (turn !== turnRef.current) return newestRef.current;
        setError(errorText(e, "Der Vorrat ließ sich nicht laden"));
        setLoading(false);
      }
    );
    newestRef.current = read;
    return read;
  }, []);

  useEffect(() => {
    fetch();

    // Refetch when the page comes back into view (other tab, HA panel switch).
    const refetchIfStale = () => {
      if (Date.now() - lastFetchRef.current > REFETCH_COALESCE_MS) fetch();
    };
    const handleVisibility = () => {
      if (document.visibilityState === "visible") refetchIfStale();
    };

    document.addEventListener("visibilitychange", handleVisibility);
    window.addEventListener("focus", refetchIfStale);
    return () => {
      document.removeEventListener("visibilitychange", handleVisibility);
      window.removeEventListener("focus", refetchIfStale);
    };
  }, [fetch]);

  const add = useCallback(async (barcode: string, storageLocation?: string, expirationDate?: string) => {
    const result = await addItemByBarcode(barcode, storageLocation, expirationDate);
    await fetch();
    return result;
  }, [fetch]);

  const remove = useCallback(async (barcode: string) => {
    const result = await mayFillCart(removeItemByBarcode(barcode));
    await fetch();
    return result;
  }, [fetch]);

  const update = useCallback(async (barcode: string, data: Parameters<typeof updateItem>[1]) => {
    const { quantity } = data;
    try {
      const saving = updateItem(barcode, data);
      const result = await (quantity === undefined ? saving : mayFillCart(saving));
      // Also right when the read after it fails.
      if (quantity !== undefined) {
        setItems((prev) => prev.map((item) => (item.barcode === barcode ? { ...item, quantity } : item)));
      }
      await fetch();
      return result;
    } catch (e) {
      // It may have got through, or the article is gone. Another amount than
      // the person saw is on the screen before they are told.
      const read = fetch();
      if (isQuantityChanged(e)) await read;
      throw e;
    }
  }, [fetch]);

  const del = useCallback(async (barcode: string) => {
    const result = await mayFillCart(deleteItem(barcode));
    await fetch();
    return result;
  }, [fetch]);

  const createCustom = useCallback(async (data: Parameters<typeof createCustomProduct>[0]) => {
    const result = await createCustomProduct(data);
    await fetch();
    return result;
  }, [fetch]);

  return { items, loading, error, refetch: fetch, add, remove, update, delete: del, createCustom };
}

/** An amount is sent once nobody has tapped − or + for this long. */
const REST_MS = 600;

type Update = ReturnType<typeof useInventory>["update"];

/** Amounts changed with − and +: shown at once, saved when the finger rests,
 *  and back to what they were when that fails. One request at a time for each
 *  article, so that an older amount never arrives after a newer one. `seen` is
 *  the amount the tapping started from: if the stock is another by now, nothing
 *  is saved and what was tapped meanwhile is dropped as well. */
export function useAmounts(update: Update, onFailure: (barcode: string, e: unknown) => void) {
  const [amounts, setAmounts] = useState<ReadonlyMap<string, number>>(new Map());
  const open = useRef(new Map<string, { value: number; seen: number; timer: number; sending: boolean }>());

  const send = useCallback(
    async (barcode: string): Promise<void> => {
      const amount = open.current.get(barcode);
      if (!amount) return;
      window.clearTimeout(amount.timer);
      amount.timer = 0;
      if (amount.sending) return; // goes out after the one before
      const { value, seen } = amount;
      amount.sending = true;
      const saving = update(barcode, { quantity: value, seen_quantity: seen });
      const failure = await withLimit(saving, ANSWER_LIMIT_MS, noAnswer()).then(
        () => null,
        (e: unknown) => ({ e })
      );
      amount.sending = false;
      // After a failure it stays: should that request have got through after
      // all, the next one is refused.
      if (!failure) amount.seen = value;
      if (amount.value !== value && !isQuantityChanged(failure?.e)) {
        // Changed meanwhile. Its own timer sends it, unless that has run out.
        if (amount.timer === 0) await send(barcode);
        return;
      }
      window.clearTimeout(amount.timer);
      open.current.delete(barcode);
      setAmounts((prev) => {
        const next = new Map(prev);
        next.delete(barcode);
        return next;
      });
      if (failure) onFailure(barcode, failure.e);
    },
    [update, onFailure]
  );

  const change = useCallback(
    (barcode: string, value: number, seen: number) => {
      const before = open.current.get(barcode);
      window.clearTimeout(before?.timer);
      const timer = window.setTimeout(() => void send(barcode), REST_MS);
      open.current.set(barcode, Object.assign(before ?? { seen, sending: false }, { value, timer }));
      setAmounts((prev) => new Map(prev).set(barcode, value));
    },
    [send]
  );

  // Who leaves the page or puts the phone away has not taken it back.
  useEffect(() => {
    const waiting = open.current;
    const sendAll = () => {
      for (const [barcode, { timer }] of waiting) if (timer !== 0) void send(barcode);
    };
    const onVisibility = () => {
      if (document.visibilityState === "hidden") sendAll();
    };
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      document.removeEventListener("visibilitychange", onVisibility);
      sendAll();
    };
  }, [send]);

  return { amounts, change };
}
