import { memo } from "react";
import { Box, ButtonBase, Typography } from "@mui/material";
import PicnicImage from "../common/PicnicImage";
import Amount from "./Amount";
import StockChips from "./StockChips";
import { expiryOf, kindOf, thumbnailUrl, type RowProps } from "./stock";

const Row = memo(({ onAmount, onOpen, ...row }: RowProps) => {
  const { item, before, today } = row;
  const expiry = expiryOf(item.expiration_date, before, today);
  const facts = [kindOf(item), item.storage_location?.name, expiry?.color ? null : expiry?.text];
  return (
    <Box
      component="li"
      sx={{ display: "flex", alignItems: "center", gap: 1.5, borderBottom: 1, borderColor: "divider" }}
    >
      <ButtonBase
        onClick={() => onOpen(item)}
        sx={{
          flex: 1,
          minWidth: 0,
          minHeight: 68,
          py: 1,
          gap: 1.5,
          justifyContent: "flex-start",
          textAlign: "left",
          borderRadius: 1,
          "&.Mui-focusVisible": { outline: "2px solid", outlineColor: "primary.main" },
        }}
      >
        <PicnicImage url={thumbnailUrl(item.image_url)} />
        <Box sx={{ minWidth: 0 }}>
          <Typography
            sx={{
              display: "-webkit-box",
              WebkitBoxOrient: "vertical",
              WebkitLineClamp: 2,
              overflow: "hidden",
              overflowWrap: "anywhere",
              lineHeight: 1.3,
            }}
          >
            {item.name}
          </Typography>
          <Typography variant="body2" color="text.secondary" sx={{ overflowWrap: "anywhere" }}>
            {facts.filter(Boolean).join(" · ")}
          </Typography>
          <StockChips {...row} />
        </Box>
      </ButtonBase>
      {/* Its buttons reach 7 px beyond what is drawn. */}
      <Box sx={{ pr: "7px" }}>
        <Amount {...row} onAmount={onAmount} />
      </Box>
    </Box>
  );
});
Row.displayName = "InventoryListRow";

/** The stock on a phone: one line for each article, a tap opens its sheet. */
const InventoryList = ({ rows }: { rows: RowProps[] }) => (
  <Box component="ul" aria-label="Vorrat" sx={{ listStyle: "none", m: 0, p: 0 }}>
    {rows.map((row) => (
      <Row key={row.item.id} {...row} />
    ))}
  </Box>
);

export default InventoryList;
