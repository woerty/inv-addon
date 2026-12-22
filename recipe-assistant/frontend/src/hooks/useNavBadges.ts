import { useCallback, useEffect } from "react";
import { useLocation } from "react-router-dom";
import { useRegisterRefresh } from "../components/RefreshProvider";
import { areaFor } from "../routes";
import { loadGroomerQuietly, useGroomerBadge } from "./useGroomer";
import { usePicnicStatus } from "./usePicnic";
import { loadCartIfChanged, loadCartIfOld, usePicnicCart } from "./usePicnicCart";
import { useOnLook, useOnReturn } from "./whileVisible";

export interface NavBadges {
  /** Articles in the Picnic cart; 0 without Picnic. */
  cart: number;
  /** What the groomer asks a person to check. */
  groomer: number;
}

/** The counters of the navigation. Only reads what is known, so it may stand
 *  in as many components as needed. */
export function useNavBadges(): NavBadges {
  const { status } = usePicnicStatus();
  const { last, askedAt } = usePicnicCart();
  const cart = askedAt >= new Date().setHours(0, 0, 0, 0) ? last : null; // not yesterday's
  const groomer = useGroomerBadge();
  return { cart: status?.enabled ? (cart?.total_items ?? 0) : 0, groomer };
}

const askNobody = () => undefined;

/** Keeps the counters loaded; stands once, in the app's frame. The cart costs
 *  a request to Picnic: it is read when the app opens, and when it is brought
 *  back or shows the start page with one older than five minutes. "Einkauf"
 *  also reads it when something may have changed it, and "Aktualisieren" does
 *  in any case. */
export function useBadgeLoading(): void {
  const { pathname } = useLocation();
  const { status, refetch: refetchStatus } = usePicnicStatus();
  const enabled = status?.enabled ?? false;
  const shopping = areaFor(pathname)?.id === "einkauf";
  const starting = pathname === "/";

  useOnLook(enabled ? loadCartIfOld : askNobody);
  useEffect(() => {
    if (enabled && starting) loadCartIfOld();
  }, [enabled, starting]);
  const { cart, revision, refetch: loadCart } = usePicnicCart();
  // Also from tab to tab: the app may have stood open there for an hour. And
  // with each new cart: a restock may have come while it was on its way.
  useEffect(() => {
    if (enabled && shopping) loadCartIfChanged();
  }, [enabled, shopping, pathname, cart, revision]);

  // The groomer's status is the app's own and cheap.
  useEffect(() => {
    void loadGroomerQuietly();
  }, [pathname]);
  useOnReturn(loadGroomerQuietly);

  useRegisterRefresh(
    useCallback(
      // Not signed in as far as known: look again, the cart follows by itself.
      () => Promise.all([enabled ? loadCart() : refetchStatus(), loadGroomerQuietly()]),
      [enabled, loadCart, refetchStatus]
    )
  );
}
