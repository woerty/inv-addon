import { memo, type MouseEvent } from "react";
import {
  Box,
  ButtonBase,
  Chip,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TableSortLabel,
  Typography,
} from "@mui/material";
import PicnicImage from "../common/PicnicImage";
import InventoryRestockButton from "../tracked/InventoryRestockButton";
import Amount from "./Amount";
import StockChips from "./StockChips";
import { expiryOf, kindOf, thumbnailUrl, type RowProps, type Sort } from "./stock";

/** The place has no column of its own where there is little room. */
const PLACE_COLUMN = { display: { xs: "none", lg: "table-cell" } } as const;
const PLACE_LINE = { display: { lg: "none" } } as const;

/** Buttons in a row that itself opens the sheet. */
const stay = (event: MouseEvent) => event.stopPropagation();

type TableRowProps = RowProps & {
  /** Unset where Picnic is not set up: then there are no rules. */
  onRule?: (barcode: string) => void;
};

const Row = memo(({ onAmount, onOpen, onRule, ...row }: TableRowProps) => {
  const { item, before, tracked, today } = row;
  const expiry = expiryOf(item.expiration_date, before, today);
  const place = item.storage_location?.name;
  return (
    <TableRow hover onClick={() => onOpen(item)} sx={{ cursor: "pointer" }}>
      <TableCell>
        {/* For the keyboard; its click reaches the row. */}
        <ButtonBase
          sx={{
            width: "100%",
            minHeight: 48,
            gap: 1.5,
            justifyContent: "flex-start",
            textAlign: "left",
            borderRadius: 1,
            "&.Mui-focusVisible": { outline: "2px solid", outlineColor: "primary.main" },
          }}
        >
          <PicnicImage url={thumbnailUrl(item.image_url)} />
          <Box sx={{ minWidth: 0 }}>
            <Typography sx={{ overflowWrap: "anywhere", lineHeight: 1.3 }}>{item.name}</Typography>
            <StockChips {...row} expiry={false} />
          </Box>
        </ButtonBase>
      </TableCell>
      <TableCell onClick={stay} sx={{ cursor: "default" }}>
        <Amount {...row} onAmount={onAmount} />
      </TableCell>
      <TableCell>
        {kindOf(item)}
        {place && (
          <Typography variant="body2" color="text.secondary" sx={PLACE_LINE}>
            {place}
          </Typography>
        )}
      </TableCell>
      <TableCell sx={PLACE_COLUMN}>{place}</TableCell>
      <TableCell>
        {expiry?.color ? (
          <Chip
            label={expiry.text}
            color={expiry.color}
            size="small"
            sx={{ height: "auto", minHeight: 24, "& .MuiChip-label": { whiteSpace: "normal", py: 0.25 } }}
          />
        ) : (
          expiry?.text
        )}
      </TableCell>
      {onRule && (
        <TableCell onClick={stay} sx={{ cursor: "default" }}>
          <InventoryRestockButton tracked={tracked} onClick={() => onRule(item.barcode)} />
        </TableCell>
      )}
    </TableRow>
  );
});
Row.displayName = "InventoryTableRow";

type Props = {
  rows: RowProps[];
  sort: Sort;
  onSort: (sort: Sort) => void;
  onRule?: (barcode: string) => void;
};

/** The stock where there is room for columns. They share the width there is,
 *  so the table is never wider than the page. */
const InventoryTable = ({ rows, sort, onSort, onRule }: Props) => {
  const sortable = (key: Sort, label: string) => (
    <TableSortLabel active={sort === key} direction="asc" onClick={() => onSort(key)} sx={{ minHeight: 44 }}>
      {label}
    </TableSortLabel>
  );
  return (
    <Table
      aria-label="Vorrat"
      sx={{ tableLayout: "fixed", "& td, & th": { px: 1.5, py: 0.75, overflowWrap: "anywhere" }, "& th": { py: 0 } }}
    >
      <TableHead>
        <TableRow>
          <TableCell sx={{ width: { xs: "36%", lg: "34%" } }}>{sortable("name", "Name")}</TableCell>
          <TableCell sx={{ width: 124 }}>{sortable("menge", "Menge")}</TableCell>
          <TableCell>Kategorie</TableCell>
          <TableCell sx={PLACE_COLUMN}>Lagerort</TableCell>
          <TableCell>{sortable("ablauf", "Ablauf")}</TableCell>
          {onRule && <TableCell sx={{ width: 104 }}>Nachkauf</TableCell>}
        </TableRow>
      </TableHead>
      <TableBody>
        {rows.map((row) => (
          <Row key={row.item.id} {...row} onRule={onRule} />
        ))}
      </TableBody>
    </Table>
  );
};

export default InventoryTable;
