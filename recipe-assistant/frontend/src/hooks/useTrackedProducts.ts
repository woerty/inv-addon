import { useCallback, useEffect, useState } from "react";
import {
  listTrackedProducts,
  createTrackedProduct,
  updateTrackedProduct,
  deleteTrackedProduct,
  resolveTrackedProductPreview,
  promoteTrackedProductBarcode,
} from "../api/client";
import type {
  TrackedProduct,
  TrackedProductCreate,
  TrackedProductUpdate,
  ResolvePreview,
  PromoteBarcodeResponse,
} from "../types";
import { errorText, isRefusal } from "../utils/format";
import { fillCart } from "./usePicnicCart";

/** A rule whose stock is below its minimum fills the cart as soon as it is
 *  saved. Steps: find the product, read cart and deliveries, add. */
const saveRule = (request: () => Promise<TrackedProduct>) =>
  fillCart(5, request, (rule) => rule.below_threshold);

export function useTrackedProducts() {
  const [items, setItems] = useState<TrackedProduct[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const refetch = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setItems(await listTrackedProducts());
    } catch (e) {
      // 503 when Picnic is disabled → render as empty state
      setItems([]);
      setError(errorText(e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    refetch();
  }, [refetch]);

  /** Unless the change was clearly refused, it may have got through: the rules
   *  are read again, without a spinner, which would close the open form. */
  const change = async <R>(request: Promise<R>): Promise<R> => {
    try {
      const result = await request;
      await refetch();
      return result;
    } catch (e) {
      if (!isRefusal(e)) void listTrackedProducts().then(setItems, () => undefined);
      throw e;
    }
  };

  const create = (data: TrackedProductCreate) => change(saveRule(() => createTrackedProduct(data)));

  const update = (barcode: string, data: TrackedProductUpdate) =>
    change(saveRule(() => updateTrackedProduct(barcode, data)));

  const remove = (barcode: string) => change(deleteTrackedProduct(barcode));

  const promote = (synthBarcode: string, newBarcode: string): Promise<PromoteBarcodeResponse> =>
    change(promoteTrackedProductBarcode(synthBarcode, newBarcode));

  return { items, loading, error, refetch, create, update, remove, promote };
}

export function useResolvePreview() {
  const [preview, setPreview] = useState<ResolvePreview | null>(null);
  const [loading, setLoading] = useState(false);

  const resolve = useCallback(async (barcode: string) => {
    if (!barcode.trim()) {
      setPreview(null);
      return;
    }
    setLoading(true);
    try {
      setPreview(await resolveTrackedProductPreview(barcode));
    } catch {
      setPreview({
        resolved: false,
        picnic_id: null,
        picnic_name: null,
        picnic_image_id: null,
        picnic_unit_quantity: null,
        reason: "error",
      });
    } finally {
      setLoading(false);
    }
  }, []);

  const clear = useCallback(() => setPreview(null), []);

  return { preview, loading, resolve, clear };
}
