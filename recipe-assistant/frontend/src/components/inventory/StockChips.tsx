import { Box, Chip } from "@mui/material";
import QuantityChips from "../picnic/QuantityChips";
import { expiryOf, type RowProps } from "./stock";

type Props = Pick<RowProps, "item" | "before" | "onOrder" | "today"> & {
  /** Off where the date has a column of its own. */
  expiry?: boolean;
};

/** What needs attention about an article: nothing for most of them. */
const StockChips = ({ item, before, onOrder, today, expiry = true }: Props) => {
  const urgent = expiry ? expiryOf(item.expiration_date, before, today) : null;
  return (
    <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.5, "&:not(:empty)": { mt: 0.5 } }}>
      {urgent?.color && <Chip label={urgent.text} color={urgent.color} size="small" />}
      <QuantityChips onOrder={onOrder} />
    </Box>
  );
};

export default StockChips;
