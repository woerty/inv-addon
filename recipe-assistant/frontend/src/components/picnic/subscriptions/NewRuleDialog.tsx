import { useEffect, useMemo, useState, type ReactNode } from "react";
import {
  Box,
  Button,
  ButtonBase,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  TextField,
  Typography,
  useMediaQuery,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";
import ChevronRightIcon from "@mui/icons-material/ChevronRight";
import InventoryIcon from "@mui/icons-material/Inventory2";
import SearchIcon from "@mui/icons-material/Search";
import { getInventory } from "../../../api/client";
import type { InventoryItem, PicnicSearchResult, TrackedProduct } from "../../../types";
import { errorText, formatUnitPrice } from "../../../utils/format";
import EmptyState from "../../common/EmptyState";
import ErrorState from "../../common/ErrorState";
import LoadingState from "../../common/LoadingState";
import PicnicImage from "../../common/PicnicImage";
import ProductSearch from "../store/ProductSearch";

/** What the new rule is for. */
export type RuleSubject = { barcode: string; name?: string } | { product: PicnicSearchResult };

type RowProps = {
  image: { url?: string | null; imageId?: string | null };
  name: string;
  detail: string;
  /** There is a rule already: it cannot get a second one. */
  taken: boolean;
  onPick: () => void;
};

const Row = ({ image, name, detail, taken, onPick }: RowProps) => (
  <ButtonBase
    onClick={onPick}
    disabled={taken}
    sx={{
      display: "flex",
      width: "100%",
      minHeight: 60,
      py: 1,
      gap: 1.5,
      textAlign: "left",
      borderBottom: 1,
      borderColor: "divider",
      opacity: taken ? 0.6 : 1,
    }}
  >
    <PicnicImage {...image} size={44} />
    <Box sx={{ flex: 1, minWidth: 0 }}>
      <Typography variant="body2" sx={{ fontWeight: 600, overflowWrap: "anywhere" }}>
        {name}
      </Typography>
      <Typography variant="caption" color="text.secondary">
        {taken ? "hat schon eine Regel" : detail}
      </Typography>
    </Box>
    {!taken && <ChevronRightIcon sx={{ color: "text.secondary" }} />}
  </ButtonBase>
);

/** The articles of the stock, or any other barcode typed in. */
const FromStock = ({ rules, onPick }: { rules: TrackedProduct[]; onPick: (subject: RuleSubject) => void }) => {
  const [items, setItems] = useState<InventoryItem[] | null>(null);
  const [error, setError] = useState("");
  const [filter, setFilter] = useState("");
  const load = () => {
    setError("");
    getInventory(undefined, "name", "asc").then(setItems, (e) =>
      setError(errorText(e, "Der Vorrat ließ sich nicht laden."))
    );
  };
  useEffect(load, []);

  const taken = useMemo(() => new Set(rules.flatMap((rule) => [rule.barcode, ...rule.inventory_barcodes])), [rules]);
  const text = filter.trim().toLowerCase();
  const found = items?.filter((item) => item.name.toLowerCase().includes(text) || item.barcode.includes(text));
  const typedBarcode = /^\d{8,14}$/.test(text) && !items?.some((item) => item.barcode === text);

  if (error) return <ErrorState message={error} onRetry={load} />;
  if (!found) return <LoadingState />;
  return (
    <>
      <TextField
        fullWidth
        type="search"
        placeholder="Name oder Barcode"
        value={filter}
        onChange={(e) => setFilter(e.target.value)}
        slotProps={{ htmlInput: { "aria-label": "Name oder Barcode" } }}
        sx={{ mb: 1, "& .MuiInputBase-root": { height: 48 } }}
      />
      {typedBarcode && (
        <Row
          image={{}}
          name={`Barcode ${text}`}
          detail="Nicht im Vorrat, trotzdem nehmen"
          taken={taken.has(text)}
          onPick={() => onPick({ barcode: text })}
        />
      )}
      {found.map((item) => (
        <Row
          key={item.barcode}
          image={{ url: item.image_url }}
          name={item.name}
          detail={`${item.quantity} da`}
          taken={taken.has(item.barcode)}
          onPick={() => onPick({ barcode: item.barcode, name: item.name })}
        />
      ))}
      {found.length === 0 && !typedBarcode && <EmptyState title="Nichts gefunden" />}
    </>
  );
};

const FromPicnic = ({ rules, onPick }: { rules: TrackedProduct[]; onPick: (subject: RuleSubject) => void }) => (
  <ProductSearch autoFocus>
    {(results) =>
      results.map((product) => (
        <Row
          key={product.picnic_id}
          image={{ imageId: product.image_id }}
          name={product.name}
          detail={[product.unit_quantity, formatUnitPrice(product.price_cents)].filter(Boolean).join(" · ")}
          taken={rules.some((rule) => rule.picnic_id === product.picnic_id)}
          onPick={() => onPick({ product })}
        />
      ))
    }
  </ProductSearch>
);

const Source = ({ icon, title, text, onClick }: { icon: ReactNode; title: string; text: string; onClick: () => void }) => (
  <ButtonBase
    onClick={onClick}
    sx={{
      display: "flex",
      width: "100%",
      gap: 2,
      p: 2,
      mb: 1.5,
      textAlign: "left",
      borderRadius: 2,
      bgcolor: "background.tile",
      "&:hover": { bgcolor: "background.tileHover" },
    }}
  >
    <Box sx={{ display: "flex", color: "primary.main" }}>{icon}</Box>
    <Box sx={{ flex: 1, minWidth: 0 }}>
      <Typography sx={{ fontWeight: 600 }}>{title}</Typography>
      <Typography variant="body2" color="text.secondary">
        {text}
      </Typography>
    </Box>
  </ButtonBase>
);

type Props = {
  open: boolean;
  rules: TrackedProduct[];
  onClose: () => void;
  onPick: (subject: RuleSubject) => void;
};

/** The first step of a new rule: what it is for. */
const NewRuleDialog = ({ open, rules, onClose, onPick }: Props) => {
  const theme = useTheme();
  const narrow = useMediaQuery(theme.breakpoints.down("sm"), { noSsr: true });
  const [source, setSource] = useState<"stock" | "picnic" | null>(null);
  useEffect(() => {
    if (open) setSource(null);
  }, [open]);

  return (
    <Dialog open={open} onClose={onClose} fullWidth maxWidth="sm" fullScreen={narrow}>
      <DialogTitle>
        {source === "stock" ? "Aus dem Vorrat wählen" : source === "picnic" ? "Picnic-Produkt suchen" : "Neue Nachkauf-Regel"}
      </DialogTitle>
      <DialogContent>
        {source === null && (
          <>
            <Source
              icon={<InventoryIcon />}
              title="Aus dem Vorrat wählen"
              text="Etwas, das ihr schon habt oder hattet"
              onClick={() => setSource("stock")}
            />
            <Source
              icon={<SearchIcon />}
              title="Picnic-Produkt suchen"
              text="Etwas, das noch nie im Vorrat war"
              onClick={() => setSource("picnic")}
            />
          </>
        )}
        {source === "stock" && <FromStock rules={rules} onPick={onPick} />}
        {source === "picnic" && <FromPicnic rules={rules} onPick={onPick} />}
      </DialogContent>
      <DialogActions>
        {source !== null && (
          <Button onClick={() => setSource(null)} sx={{ minHeight: 44, mr: "auto" }}>
            Zurück
          </Button>
        )}
        <Button onClick={onClose} sx={{ minHeight: 44 }}>
          Abbrechen
        </Button>
      </DialogActions>
    </Dialog>
  );
};

export default NewRuleDialog;
