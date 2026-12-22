import type { ReactNode } from "react";
import { Box, Divider, Skeleton, Typography } from "@mui/material";
import LocalShippingIcon from "@mui/icons-material/LocalShipping";
import { Link } from "react-router-dom";
import type { NextDelivery, useDelivery } from "../../hooks/useDelivery";
import { cartCents } from "../../utils/cart";
import { formatNearDay, formatPrice, formatTime } from "../../utils/format";
import TodayCard, { NotLoaded } from "./TodayCard";

/** Every state of a row has this height, so an answer moves nothing. */
const ROW_HEIGHT = 56;

type RowProps = {
  to: string;
  main: string;
  sub?: string;
  /** What one looks for first: as large as "Zuletzt …" of the cats. */
  large?: boolean;
  /** There is nothing. */
  quiet?: boolean;
};

const Row = ({ to, main, sub, large, quiet }: RowProps) => (
  <Box
    component={Link}
    to={to}
    sx={{
      display: "flex",
      flexDirection: "column",
      justifyContent: "center",
      minHeight: ROW_HEIGHT,
      color: "inherit",
      textDecoration: "none",
      borderRadius: 1,
      "&:focus-visible": { outline: "2px solid", outlineColor: "primary.main" },
    }}
  >
    <Typography
      variant={large ? "h6" : "body1"}
      component="p"
      noWrap
      color={quiet ? "text.secondary" : undefined}
      sx={{ lineHeight: large ? 1.35 : undefined, fontWeight: quiet ? 400 : 600 }}
    >
      {main}
    </Typography>
    {sub && (
      <Typography variant="body2" color="text.secondary" noWrap>
        {sub}
      </Typography>
    )}
  </Box>
);

const RowOnItsWay = () => (
  <Box sx={{ display: "flex", flexDirection: "column", justifyContent: "center", height: ROW_HEIGHT }}>
    <Skeleton width="65%" />
    <Skeleton width="35%" />
  </Box>
);

const when = ({ order, start, end }: NextDelivery, now: Date): string => {
  const from = start ?? order.delivery_time;
  if (from === null) return "Eine Lieferung ist unterwegs";
  const times = [from, end].filter(Boolean).map(formatTime).join("–");
  return `${formatNearDay(from, now)}, ${times} Uhr`;
};

const about = ({ order, expected, overdue, more }: NextDelivery): string =>
  [
    overdue ? "sollte schon da sein" : expected && "voraussichtlich",
    order.total_items && `${order.total_items} Artikel`,
    more > 0 && `danach noch ${more === 1 ? "eine Lieferung" : `${more} Lieferungen`}`,
  ]
    .filter(Boolean)
    .join(" · ");

/** The next Picnic delivery, and what is in the cart. As long as the card is
 *  there it has these two rows, whatever is known. */
const DeliveryCard = ({ delivery, now }: { delivery: ReturnType<typeof useDelivery>; now: Date }) => {
  const { enabled, settled, orders, next, ordersFailed, reloadOrders, cart, cartFailed, reloadCart } = delivery;
  const outdated = enabled && ((ordersFailed && orders !== null) || (cartFailed && cart !== null));
  const reload = () => Promise.all([ordersFailed && reloadOrders(), cartFailed && reloadCart()]);

  let rows: ReactNode;
  if (enabled || !settled) {
    rows = (
      <>
        {next ? (
          <Row to="/einkauf/bestellungen" main={when(next, now)} sub={about(next)} large />
        ) : orders ? (
          <Row to="/einkauf/bestellungen" main="Keine Lieferung geplant" quiet />
        ) : ordersFailed ? (
          <NotLoaded what="Bestellungen" onRetry={reloadOrders} height={ROW_HEIGHT} />
        ) : (
          <RowOnItsWay />
        )}
        <Divider />
        {cart ? (
          cart.total_items > 0 ? (
            <Row
              to="/einkauf/warenkorb"
              main="Im Warenkorb"
              sub={`${cart.total_items} Artikel · ${formatPrice(cartCents(cart))}`}
            />
          ) : (
            <Row to="/einkauf/warenkorb" main="Der Warenkorb ist leer" quiet />
          )
        ) : cartFailed ? (
          <NotLoaded what="Warenkorb" onRetry={reloadCart} height={ROW_HEIGHT} />
        ) : (
          <RowOnItsWay />
        )}
      </>
    );
  } else {
    // It was there already when that turned out; the next time it is not.
    rows = delivery.statusFailed ? (
      <NotLoaded onRetry={delivery.reloadStatus} />
    ) : delivery.needsLogin ? (
      <Row to="/einkauf/anmelden" main="Picnic ist nicht angemeldet" sub="Zur Anmeldung" />
    ) : (
      <Row to="/einkauf/warenkorb" main="Picnic ist nicht eingerichtet" quiet />
    );
  }

  return (
    <TodayCard
      title="Lieferung"
      icon={<LocalShippingIcon />}
      to="/einkauf/bestellungen"
      titleOnly
      outdated={outdated}
      onRetry={reload}
    >
      <Box sx={{ mb: -1 }}>{rows}</Box>
    </TodayCard>
  );
};

export default DeliveryCard;
