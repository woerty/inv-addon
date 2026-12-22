import type { ReactNode } from "react";
import { Box, Typography } from "@mui/material";
import { usePicnicDelivered, usePicnicPendingOrders } from "../../../hooks/usePicnicOrders";
import { useRegisterRefresh } from "../../RefreshProvider";
import EmptyState from "../../common/EmptyState";
import ErrorState from "../../common/ErrorState";
import LoadingState from "../../common/LoadingState";
import ImportSection from "./ImportSection";
import OrderCard from "./OrderCard";

const Section = ({ title, children }: { title: string; children: ReactNode }) => (
  <Box component="section" sx={{ mb: 4 }}>
    <Typography variant="h6" component="h2" sx={{ mb: 1 }}>{title}</Typography>
    {children}
  </Box>
);

const Cards = ({ children }: { children: ReactNode }) => (
  <Box sx={{ display: "grid", gap: 1, gridTemplateColumns: "minmax(0, 1fr)" }}>{children}</Box>
);

/** Orders under way, the last ones that came, and deliveries to book in. */
export default function OrdersTab() {
  const { orders, loading, error, refetch } = usePicnicPendingOrders(); // refreshed by PicnicGate
  const delivered = usePicnicDelivered();
  useRegisterRefresh(delivered.refetch);

  return (
    <Box
      sx={{
        display: "grid",
        gridTemplateColumns: { xs: "minmax(0, 1fr)", md: "repeat(2, minmax(0, 1fr))" },
        columnGap: 3,
        alignItems: "start",
      }}
    >
      <Box>
        <Section title="Unterwegs">
          {loading ? (
            <LoadingState />
          ) : error ? (
            <ErrorState message={error} onRetry={refetch} />
          ) : orders.length === 0 ? (
            <EmptyState title="Keine Lieferung geplant" />
          ) : (
            <Cards>{orders.map(order => <OrderCard key={order.delivery_id} order={order} />)}</Cards>
          )}
        </Section>
        <Section title="Zuletzt geliefert">
          {delivered.orders ? (
            delivered.orders.length > 0 ? (
              <Cards>{delivered.orders.map(order => <OrderCard key={order.delivery_id} order={order} />)}</Cards>
            ) : (
              <EmptyState title="Noch keine Lieferung" />
            )
          ) : delivered.error ? (
            <ErrorState message={delivered.error} onRetry={delivered.refetch} />
          ) : (
            <LoadingState />
          )}
        </Section>
      </Box>
      <Section title="Lieferung einbuchen">
        <Typography variant="body2" color="text.secondary" sx={{ mb: 1.5 }}>
          Bringt das Gelieferte in den Vorrat. Jede Lieferung lässt sich nur einmal einbuchen: Was du überspringst,
          kommt nicht in den Vorrat.
        </Typography>
        <ImportSection />
      </Section>
    </Box>
  );
}
