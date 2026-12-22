import type { ReactNode } from "react";
import { Box, Card, CardActionArea, Chip, Typography } from "@mui/material";
import RepeatIcon from "@mui/icons-material/Repeat";
import { formatPrice, isUndeliverable } from "../../utils/format";
import PicnicImage from "../common/PicnicImage";

export interface TileProduct {
  picnic_id: string;
  name: string;
  unit_quantity: string | null;
  image_id: string | null;
  price_cents: number | null;
  /** Before the offer. */
  original_price_cents?: number | null;
  /** On the picture, e.g. "20 % Rabatt". */
  promo_label?: string | null;
}

type Props = {
  product: TileProduct;
  /** There is a restock rule for it. */
  hasRule: boolean;
  onClick: (picnicId: string) => void;
  /** Chips below the price. */
  children?: ReactNode;
};

/** A product in a grid (search, offers). */
const ProductTile = ({ product, hasRule, onClick, children }: Props) => {
  const { picnic_id, name, unit_quantity, image_id, price_cents, original_price_cents, promo_label } = product;
  const gone = isUndeliverable(price_cents);
  const before = !gone && price_cents != null && !isUndeliverable(original_price_cents) ? original_price_cents : null;
  return (
    <Card variant="outlined" sx={{ height: "100%" }}>
      <CardActionArea
        onClick={() => onClick(picnic_id)}
        sx={{
          height: "100%",
          display: "flex",
          flexDirection: "column",
          alignItems: "stretch",
          justifyContent: "flex-start",
          position: "relative",
        }}
      >
        {promo_label && (
          <Chip label={promo_label} size="small" color="error" sx={{ position: "absolute", top: 6, left: 6, zIndex: 1, maxWidth: "calc(100% - 12px)" }} />
        )}
        <PicnicImage imageId={image_id} size="card" />
        <Box sx={{ p: 1.25 }}>
          <Typography
            variant="body2"
            sx={{
              fontWeight: 600,
              lineHeight: 1.35,
              overflowWrap: "anywhere",
              // Two lines, also for a short name: prices stand side by side.
              minHeight: "2.7em",
              display: "-webkit-box",
              WebkitLineClamp: 2,
              WebkitBoxOrient: "vertical",
              overflow: "hidden",
            }}
          >
            {name}
          </Typography>
          <Box sx={{ display: "flex", flexWrap: "wrap", alignItems: "baseline", columnGap: 0.75, mt: 0.5 }}>
            {gone ? (
              <Typography variant="caption" color="warning.main">
                Für dieses Lieferfenster nicht lieferbar
              </Typography>
            ) : (
              <Typography variant="body2" sx={{ fontWeight: 700, color: before != null ? "error.light" : undefined }}>
                {formatPrice(price_cents)}
              </Typography>
            )}
            {before != null && (
              <Typography variant="caption" color="text.secondary" sx={{ textDecoration: "line-through" }}>
                {formatPrice(before)}
              </Typography>
            )}
            <Typography variant="caption" color="text.secondary">
              {unit_quantity}
            </Typography>
            {hasRule && (
              <RepeatIcon
                titleAccess="Nachkauf-Regel eingerichtet"
                sx={{ fontSize: 16, color: "text.secondary", alignSelf: "center" }}
              />
            )}
          </Box>
          <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.5, mt: 0.5 }}>{children}</Box>
        </Box>
      </CardActionArea>
    </Card>
  );
};

export default ProductTile;
