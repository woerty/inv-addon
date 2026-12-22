import WarningAmberIcon from "@mui/icons-material/WarningAmber";
import { Typography } from "@mui/material";
import type { LowStockItem } from "../../types";
import TodayCard, { Line, NotLoaded } from "./TodayCard";

/** More than these are a number: the list belongs to the stock page. */
const SHOWN = 5;

type Props = {
  /** null: the stock could not be read. */
  items: LowStockItem[] | null;
  outdated: boolean;
  onRetry: () => Promise<unknown>;
};

/** Articles below the minimum of their restock rule, the emptiest first. */
const LowStockCard = ({ items, outdated, onRetry }: Props) => (
  <TodayCard
    title={items ? "Geht zur Neige" : "Vorrat"}
    icon={<WarningAmberIcon />}
    to="/vorrat"
    outdated={outdated}
    onRetry={onRetry}
  >
    {items === null && <NotLoaded onRetry={onRetry} />}
    {items?.length === 0 && <Typography color="text.secondary">Es ist genug da</Typography>}
    {items?.slice(0, SHOWN).map(({ barcode, name, quantity, min_quantity }) => (
      <Line
        key={barcode}
        name={name}
        value={`${quantity === 0 ? "leer" : `noch ${quantity}`}, mindestens ${min_quantity}`}
        dot={quantity === 0 ? "error" : "warning"}
      />
    ))}
    {items && items.length > SHOWN && (
      <Typography variant="body2" color="text.secondary" sx={{ mt: 0.5 }}>
        und {items.length - SHOWN} weitere
      </Typography>
    )}
  </TodayCard>
);

export default LowStockCard;
