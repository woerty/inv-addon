import { useCallback, useEffect, useState } from "react";
import { getOffers } from "../api/client";
import type { OfferItem } from "../types";
import { errorText } from "../utils/format";

export function usePicnicOffers() {
  const [offers, setOffers] = useState<OfferItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const refetch = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const result = await getOffers();
      setOffers(result.offers);
    } catch (e) {
      setOffers([]);
      setError(errorText(e, "Die Angebote ließen sich nicht laden."));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { refetch(); }, [refetch]);

  return { offers, loading, error, refetch };
}
