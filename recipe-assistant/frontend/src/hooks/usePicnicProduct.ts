import { useCallback, useRef, useState } from "react";
import { getProductDetail } from "../api/client";
import type { ProductDetail } from "../types";
import { errorText } from "../utils/format";

export function usePicnicProduct() {
  const [product, setProduct] = useState<ProductDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const newest = useRef(0); // the answer for another product must not show

  /** The same product stays on screen while it is read again. */
  const load = useCallback(async (picnicId: string) => {
    const turn = ++newest.current;
    setLoading(true);
    setProduct((shown) => (shown?.picnic_id === picnicId ? shown : null));
    setError(null);
    try {
      const data = await getProductDetail(picnicId);
      if (turn === newest.current) setProduct(data);
    } catch (e) {
      if (turn === newest.current) setError(errorText(e, "Das Produkt ließ sich nicht laden."));
    } finally {
      if (turn === newest.current) setLoading(false);
    }
  }, []);

  return { product, loading: loading && product === null, error, load };
}
