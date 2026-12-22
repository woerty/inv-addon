import { useState } from "react";
import { Box, ButtonBase, Chip, Collapse, Paper, Typography } from "@mui/material";
import ExpandMoreIcon from "@mui/icons-material/ExpandMore";
import type { PendingOrder } from "../../../types";
import { formatNearDay, formatPrice, formatTime, isUndeliverable, orderStatusLabel } from "../../../utils/format";
import PicnicImage from "../../common/PicnicImage";

const span = (start: string | null, end: string | null): string => [start, end].filter(Boolean).map(formatTime).join("–");

/** When it comes or came, and what else is known about the time. */
const timesOf = (order: PendingOrder): { main: string; sub: string } => {
  const { delivered_at, slot_start, slot_end, eta_start, eta_end, delivery_time } = order;
  const slot = slot_start ? `Lieferfenster ${span(slot_start, slot_end)} Uhr` : "";
  if (delivered_at) return { main: `${formatNearDay(delivered_at)}, ${formatTime(delivered_at)} Uhr`, sub: slot };
  if (eta_start) {
    return { main: `${formatNearDay(eta_start)}, voraussichtlich ${span(eta_start, eta_end)} Uhr`, sub: slot };
  }
  const start = slot_start ?? delivery_time;
  if (!start) return { main: "Liefertermin nicht bekannt", sub: "" };
  return { main: `${formatNearDay(start)}, ${span(start, slot_end)} Uhr`, sub: "" };
};

const statusColor = (status: string) => (status.toUpperCase() === "CURRENT" ? "primary" : "default");

/** An order: when it comes or came; a tap shows its articles. */
export default function OrderCard({ order }: { order: PendingOrder }) {
  const [open, setOpen] = useState(false);
  const { main, sub } = timesOf(order);
  const about = [
    order.total_items === null ? "Artikel gerade nicht abrufbar" : `${order.total_items} Artikel`,
    formatPrice(order.total_price_cents),
  ].filter(Boolean).join(" · ");
  const hasItems = order.items.length > 0;

  return (
    <Paper variant="outlined" sx={{ borderRadius: 2, overflow: "hidden" }}>
      <ButtonBase
        onClick={() => setOpen((now) => !now)}
        disabled={!hasItems}
        aria-expanded={hasItems ? open : undefined}
        sx={{ width: "100%", p: 1.5, gap: 1, textAlign: "left", minHeight: 64 }}
      >
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography sx={{ fontWeight: 600 }}>{main}</Typography>
          <Typography variant="body2" color="text.secondary">{about}</Typography>
          {sub && <Typography variant="body2" color="text.secondary">{sub}</Typography>}
        </Box>
        <Chip
          label={orderStatusLabel(order.status)}
          size="small"
          color={statusColor(order.status)}
          variant="outlined"
          sx={{ flexShrink: 0 }}
        />
        {hasItems && (
          <ExpandMoreIcon
            sx={{ color: "text.secondary", transform: open ? "rotate(180deg)" : "none", transition: "transform 0.2s" }}
          />
        )}
      </ButtonBase>
      <Collapse in={open} unmountOnExit>
        <Box sx={{ px: 1.5, pb: 1 }}>
          {order.items.map((item) => {
            const reduced = item.promo_price_cents != null && item.price_cents != null;
            const priced = item.price_cents != null && !isUndeliverable(item.price_cents);
            return (
              <Box
                key={item.picnic_id}
                sx={{ display: "flex", alignItems: "center", gap: 1.5, py: 0.75, borderTop: 1, borderColor: "divider" }}
              >
                <PicnicImage imageId={item.image_id} size={36} />
                <Box sx={{ flex: 1, minWidth: 0 }}>
                  <Typography variant="body2" sx={{ overflowWrap: "anywhere" }}>{item.name}</Typography>
                  {item.promo_text && (
                    <Typography variant="caption" color="error.light">{item.promo_text}</Typography>
                  )}
                </Box>
                <Typography variant="body2" color="text.secondary">{item.quantity} ×</Typography>
                <Box sx={{ minWidth: 60, textAlign: "right" }}>
                  {reduced && priced && (
                    <Typography variant="caption" color="text.secondary" component="div" sx={{ textDecoration: "line-through" }}>
                      {formatPrice(item.price_cents! * item.quantity)}
                    </Typography>
                  )}
                  <Typography variant="body2" sx={{ fontWeight: 600 }}>
                    {priced && formatPrice((item.promo_price_cents ?? item.price_cents!) * item.quantity)}
                  </Typography>
                </Box>
              </Box>
            );
          })}
        </Box>
      </Collapse>
    </Paper>
  );
}
