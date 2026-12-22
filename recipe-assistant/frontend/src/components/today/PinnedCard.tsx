import PushPinIcon from "@mui/icons-material/PushPin";
import { Typography } from "@mui/material";
import type { PinnedProduct } from "../../types";
import TodayCard, { Line } from "./TodayCard";

type Props = { products: PinnedProduct[]; outdated: boolean; onRetry: () => Promise<unknown> };

const isLow = ({ quantity, min_quantity }: PinnedProduct) => min_quantity !== null && quantity < min_quantity;

/** The articles somebody wants to keep an eye on. */
const PinnedCard = ({ products, outdated, onRetry }: Props) => (
  <TodayCard title="Angepinnt" icon={<PushPinIcon />} to="/vorrat" outdated={outdated} onRetry={onRetry}>
    {products.length === 0 && <Typography color="text.secondary">Nichts mehr angepinnt</Typography>}
    {products.map((product) => (
      <Line
        key={product.barcode}
        name={product.name}
        value={product.quantity === 0 ? "leer" : `${product.quantity} da`}
        dot={product.quantity === 0 ? "error" : isLow(product) ? "warning" : undefined}
      />
    ))}
  </TodayCard>
);

export default PinnedCard;
