import { Box, Typography } from "@mui/material";
import QuantityStepper from "../common/QuantityStepper";
import type { RowProps } from "./stock";

/** − n + of a row. What an empty article needs stands below, in room that is
 *  always there: the row keeps its height when the last one is taken. */
const Amount = ({ item, amount, tracked, onOrder, onAmount }: Omit<RowProps, "before" | "today" | "onOpen">) => {
  const toBuy = tracked !== undefined && onOrder === 0;
  return (
    <Box role="group" aria-label={`Menge von ${item.name}`} sx={{ position: "relative", display: "inline-flex" }}>
      <QuantityStepper value={amount} onChange={(next) => onAmount(item, next)} />
      {amount === 0 && (
        <Typography
          variant="caption"
          color={toBuy ? "error" : "text.secondary"}
          sx={{
            position: "absolute",
            top: "calc(100% - 3px)",
            left: 0,
            right: 0,
            textAlign: "center",
            lineHeight: 1.2,
            pointerEvents: "none",
          }}
        >
          {toBuy ? "nachkaufen" : "leer"}
        </Typography>
      )}
    </Box>
  );
};

export default Amount;
