import { useCallback, useMemo, useState } from "react";
import { useLocation } from "react-router-dom";
import { Alert, Badge, Box, CircularProgress, Container, Tab, Tabs } from "@mui/material";
import { usePicnicStatus } from "../hooks/usePicnic";
import { usePicnicCart } from "../hooks/usePicnicCart";
import { usePicnicPendingOrders } from "../hooks/usePicnicOrders";
import { useTrackedProducts } from "../hooks/useTrackedProducts";
import { useRegisterRefresh } from "../components/RefreshProvider";
import StoreTab from "../components/picnic/store/StoreTab";
import OffersTab from "../components/picnic/offers/OffersTab";
import CartTab from "../components/picnic/cart/CartTab";
import OrdersTab from "../components/picnic/orders/OrdersTab";
import SubscriptionsTab from "../components/picnic/subscriptions/SubscriptionsTab";
import ProductDetailModal from "../components/picnic/store/ProductDetailModal";
import SubscribeDialog from "../components/picnic/SubscribeDialog";
import type { PicnicSearchResult, TrackedProductCreate } from "../types";

const ORDERS_TAB = 3;

export default function PicnicStorePage() {
  const { status, loading: statusLoading } = usePicnicStatus();
  const { cart, loading: cartLoading, add: cartAdd, remove: cartRemove, clear: cartClear, refetch: cartRefetch } = usePicnicCart();
  const { orders, quantityMap: orderQuantities, loading: ordersLoading, refetch: ordersRefetch } = usePicnicPendingOrders();
  const { items: tracked, create: createTracked } = useTrackedProducts();

  // Callers can deep-link a tab, e.g. the inventory's "Picnic-Bestellung importieren".
  const location = useLocation();
  const [tab, setTab] = useState(
    (location.state as { tab?: string } | null)?.tab === "orders" ? ORDERS_TAB : 0,
  );
  const [detailId, setDetailId] = useState<string | null>(null);
  const [subscribeTarget, setSubscribeTarget] = useState<PicnicSearchResult | null>(null);

  const cartQuantities = useMemo(() => {
    const map: Record<string, number> = {};
    for (const item of cart?.items ?? []) map[item.picnic_id] = item.quantity;
    return map;
  }, [cart]);

  const inventoryQuantities = useMemo<Record<string, number>>(() => ({}), []);

  const subscribedIds = useMemo(() => new Set(tracked.map(t => t.picnic_id)), [tracked]);

  const handleCartAdd = useCallback(async (picnicId: string, count = 1) => {
    await cartAdd(picnicId, count);
  }, [cartAdd]);

  const handleCartRemove = useCallback(async (picnicId: string, count = 1) => {
    await cartRemove(picnicId, count);
  }, [cartRemove]);

  const handleCartClear = useCallback(async () => {
    await cartClear();
  }, [cartClear]);

  const refreshPicnic = useCallback(async () => {
    await Promise.all([cartRefetch(), ordersRefetch()]);
  }, [cartRefetch, ordersRefetch]);
  useRegisterRefresh(refreshPicnic);

  // Said by the page, not by the cart: that one goes away when it reloads.
  const [orderUnclear, setOrderUnclear] = useState(false);
  const handleOrderPlaced = useCallback(async (confirmed: boolean) => {
    setOrderUnclear(!confirmed);
    await Promise.all([cartRefetch(), ordersRefetch()]);
    setTab(ORDERS_TAB);
  }, [cartRefetch, ordersRefetch]);

  const handleSubscribe = useCallback(async (data: TrackedProductCreate) => {
    await createTracked(data);
    setSubscribeTarget(null);
  }, [createTracked]);

  if (statusLoading) return <Box display="flex" justifyContent="center" py={8}><CircularProgress /></Box>;
  if (!status?.enabled) return <Container maxWidth="sm" sx={{ mt: 4 }}><Alert severity="info">Picnic ist nicht konfiguriert.</Alert></Container>;

  return (
    <Container maxWidth="lg" sx={{ mt: 2, mb: 4 }}>
      <Tabs value={tab} onChange={(_, v) => setTab(v)} sx={{ mb: 2 }}>
        <Tab label="Store" />
        <Tab label="Angebote" />
        <Tab label={<Badge badgeContent={cart?.total_items ?? 0} color="primary" max={99}><Box sx={{ px: 1 }}>Warenkorb</Box></Badge>} />
        <Tab label="Bestellungen" />
        <Tab label="Abos" />
      </Tabs>

      {orderUnclear && (
        <Alert severity="warning" sx={{ mb: 2 }} onClose={() => setOrderUnclear(false)}>
          Unklar, ob die Bestellung angekommen ist. Bitte in der Picnic-App nachsehen, bevor du noch einmal bestellst.
        </Alert>
      )}

      {tab === 0 && <StoreTab cartQuantities={cartQuantities} orderQuantities={orderQuantities} inventoryQuantities={inventoryQuantities} subscribedIds={subscribedIds} onProductClick={setDetailId} />}
      {tab === 1 && <OffersTab onProductClick={setDetailId} />}
      {tab === 2 && <CartTab cart={cart} loading={cartLoading} onAdd={handleCartAdd} onRemove={handleCartRemove} onClear={handleCartClear} onProductClick={setDetailId} onOrderPlaced={handleOrderPlaced} />}
      {tab === 3 && <OrdersTab orders={orders} loading={ordersLoading} />}
      {tab === 4 && <SubscriptionsTab orderQuantities={orderQuantities} onReconciled={refreshPicnic} />}

      <ProductDetailModal
        picnicId={detailId}
        onClose={() => setDetailId(null)}
        onCartAdd={handleCartAdd}
        onCartRemove={handleCartRemove}
        onSubscribe={(picnicId, name) =>
          setSubscribeTarget({ picnic_id: picnicId, name, image_id: null, unit_quantity: null, price_cents: null })
        }
      />

      <SubscribeDialog
        product={subscribeTarget}
        onClose={() => setSubscribeTarget(null)}
        onSubmit={handleSubscribe}
      />
    </Container>
  );
}
