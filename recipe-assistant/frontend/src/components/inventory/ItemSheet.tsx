import { useRef, useState, type ReactNode } from "react";
import {
  Alert,
  Box,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  IconButton,
  InputAdornment,
  Switch,
  TextField,
  Typography,
  useMediaQuery,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";
import ClearIcon from "@mui/icons-material/Clear";
import CloseIcon from "@mui/icons-material/Close";
import ContentCopyIcon from "@mui/icons-material/ContentCopy";
import DeleteOutlineIcon from "@mui/icons-material/DeleteOutline";
import type { updateItem } from "../../api/client";
import { useCloseOnBack } from "../../hooks/useCloseOnBack";
import type { InventoryItem, TrackedProduct } from "../../types";
import { formatDate } from "../../utils/format";
import { useConfirm } from "../common/ConfirmProvider";
import PicnicImage from "../common/PicnicImage";
import { useUnsavedChanges } from "../layout/LeaveGuard";
import { useNotification } from "../NotificationProvider";
import ChoiceField from "./ChoiceField";
import StockChips from "./StockChips";
import { UNKNOWN_NAME } from "./stock";

export type InventoryUpdate = Parameters<typeof updateItem>[1];

/** What was touched, as it stands in the fields. */
type Draft = {
  name?: string;
  category?: string;
  place?: string;
  expiry?: string;
  amount?: string;
  /** The amount that stood there when the field was first touched. */
  seen?: number;
  onSheet?: boolean;
};

const TARGET = { width: 44, height: 44 } as const;

type Props = {
  open: boolean;
  item: InventoryItem;
  amount: number;
  tracked: TrackedProduct | undefined;
  onOrder: number;
  today: string;
  categories: string[];
  places: string[];
  onClose: () => void;
  /** Resolves true when the change went through, and with a sentence when the
   *  stock is no longer the amount that was seen: then `amount` is the new one. */
  onSave: (item: InventoryItem, changes: InventoryUpdate) => Promise<boolean | string>;
  /** Asks first; resolves true when the article is gone. */
  onDelete: (item: InventoryItem) => Promise<boolean>;
  onLookUp: (item: InventoryItem) => Promise<void>;
  /** Unset where Picnic is not set up: then there are no rules. */
  onRule?: (barcode: string) => void;
};

/** A line with something to do at its right end. */
const Line = ({ title, text, children }: { title: string; text: string; children: ReactNode }) => (
  <Box sx={{ display: "flex", alignItems: "center", gap: 1.5 }}>
    <Box sx={{ flex: 1, minWidth: 0 }}>
      <Typography>{title}</Typography>
      <Typography variant="body2" color="text.secondary">
        {text}
      </Typography>
    </Box>
    {children}
  </Box>
);

/** Everything about one article; what is typed here is saved with the button.
 *  Mount it anew for each opening, so nothing is left from the last one. */
const ItemSheet = ({
  open,
  item,
  amount,
  tracked,
  onOrder,
  today,
  categories,
  places,
  onClose,
  onSave,
  onDelete,
  onLookUp,
  onRule,
}: Props) => {
  const theme = useTheme();
  const phone = useMediaQuery(theme.breakpoints.down("sm"), { noSsr: true });
  const confirm = useConfirm();
  const { notify } = useNotification();
  const barcodeField = useRef<HTMLInputElement>(null);
  const [busy, setBusy] = useState(false);
  const [amountMoved, setAmountMoved] = useState("");

  // Only what was touched: the rest follows the article.
  const [draft, setDraft] = useState<Draft>({});
  const set = (change: Draft) => setDraft((prev) => ({ ...prev, ...change }));
  const name = draft.name ?? item.name;
  const category = draft.category ?? item.category;
  const place = draft.place ?? item.storage_location?.name ?? "";
  const expiry = draft.expiry ?? item.expiration_date ?? "";
  const amountText = draft.amount ?? String(amount);
  const onSheet = draft.onSheet ?? item.include_in_sheet;

  const badAmount = !/^\d{1,5}$/.test(amountText);
  const changes: InventoryUpdate = {
    ...(name.trim() !== item.name && { name: name.trim() }),
    ...(category.trim() !== item.category && { category: category.trim() }),
    ...(place.trim() !== (item.storage_location?.name ?? "") && { storage_location: place.trim() }),
    ...(expiry !== (item.expiration_date ?? "") && { expiration_date: expiry || null }),
    ...((badAmount || Number(amountText) !== amount) && {
      quantity: Number(amountText),
      seen_quantity: draft.seen,
    }),
    ...(onSheet !== item.include_in_sheet && { include_in_sheet: onSheet }),
  };
  const changed = Object.keys(changes).length > 0;
  const badName = changes.name === "";
  const badCategory = changes.category === "";
  const unsaved = `Die Änderung an „${item.name}“ ist noch nicht gespeichert.`;
  useUnsavedChanges(open && changed, unsaved);

  const run = async (action: () => Promise<unknown>) => {
    setBusy(true);
    await action();
    setBusy(false);
  };

  const save = async () => {
    const saved = await onSave(item, changes);
    if (saved === true) onClose();
    if (typeof saved !== "string") return;
    // The field shows what is there now; the rest of the draft stays.
    set({ amount: undefined, seen: undefined });
    setAmountMoved(saved);
  };

  const close = async () => {
    if (busy) return;
    const drop =
      !changed ||
      (await confirm({ title: "Änderungen verwerfen?", text: unsaved, confirmLabel: "Verwerfen", danger: true }));
    if (drop) onClose();
  };
  useCloseOnBack(open, close);

  const copyBarcode = async () => {
    try {
      await navigator.clipboard.writeText(item.barcode);
    } catch {
      // Without https, or inside Home Assistant, the browser has only the old way.
      barcodeField.current?.select();
      if (!document.execCommand("copy")) {
        notify("Kopieren ging nicht, der Barcode ist markiert", "warning");
        return;
      }
    }
    notify("Barcode kopiert", "success");
  };

  return (
    <Dialog open={open} onClose={close} fullScreen={phone} fullWidth maxWidth="sm" aria-labelledby="item-sheet-title">
      <DialogTitle id="item-sheet-title" sx={{ display: "flex", alignItems: "center", gap: 1, py: 1, pr: 1 }}>
        <Box component="span" sx={{ flex: 1 }}>
          Artikel
        </Box>
        <IconButton onClick={close} aria-label="Schließen" sx={TARGET}>
          <CloseIcon />
        </IconButton>
      </DialogTitle>
      <DialogContent dividers sx={{ px: { xs: 2, sm: 3 } }}>
        <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
          <Box sx={{ display: "flex", gap: 2 }}>
            <PicnicImage url={item.image_url} size={96} />
            <Box sx={{ flex: 1, minWidth: 0 }}>
              <TextField
                label="Name"
                value={name}
                onChange={(e) => set({ name: e.target.value.replace(/\n/g, " ") })}
                // A long name wraps instead of scrolling.
                multiline
                fullWidth
                error={badName}
                helperText={badName ? "Ein Name fehlt" : undefined}
              />
              <Typography variant="body2" color="text.secondary" sx={{ mt: 0.75 }}>
                Hinzugefügt am {formatDate(item.added_date)}
              </Typography>
              <StockChips item={item} before={amount} onOrder={onOrder} today={today} />
            </Box>
          </Box>

          {item.name === UNKNOWN_NAME && (
            <Line title="Kein Name bekannt" text="Noch einmal in den Barcode-Datenbanken nachsehen">
              <Button
                variant="outlined"
                onClick={() => run(() => onLookUp(item))}
                disabled={busy}
                sx={{ minHeight: 44, flexShrink: 0 }}
              >
                Nachschlagen
              </Button>
            </Line>
          )}

          {amountMoved && <Alert severity="warning">{amountMoved}</Alert>}
          <Box sx={{ display: "grid", gridTemplateColumns: { xs: "1fr 2fr", sm: "1fr 1fr" }, gap: 2 }}>
            <TextField
              label="Menge"
              value={amountText}
              onChange={(e) => set({ amount: e.target.value.trim(), seen: draft.seen ?? amount })}
              error={badAmount}
              helperText={badAmount ? "Eine ganze Zahl" : undefined}
              slotProps={{ htmlInput: { inputMode: "numeric" } }}
            />
            <TextField
              label="Ablaufdatum"
              type="date"
              value={expiry}
              onChange={(e) => set({ expiry: e.target.value })}
              slotProps={{
                inputLabel: { shrink: true },
                input: {
                  endAdornment: expiry && (
                    <InputAdornment position="end">
                      <IconButton
                        onClick={() => set({ expiry: "" })}
                        aria-label="Ablaufdatum entfernen"
                        edge="end"
                        sx={TARGET}
                      >
                        <ClearIcon fontSize="small" />
                      </IconButton>
                    </InputAdornment>
                  ),
                },
              }}
            />
          </Box>
          <ChoiceField
            label="Kategorie"
            value={category}
            onChange={(next) => set({ category: next })}
            options={categories}
            error={badCategory}
            helperText={badCategory ? "Eine Kategorie fehlt" : undefined}
          />
          <ChoiceField
            label="Lagerort"
            value={place}
            onChange={(next) => set({ place: next })}
            options={places}
            helperText={place.trim() && !places.includes(place.trim()) ? "Wird als neuer Lagerort angelegt" : undefined}
          />
          <TextField
            label="Barcode"
            value={item.barcode}
            inputRef={barcodeField}
            slotProps={{
              input: {
                readOnly: true,
                endAdornment: (
                  <InputAdornment position="end">
                    <IconButton onClick={copyBarcode} aria-label="Barcode kopieren" edge="end" sx={TARGET}>
                      <ContentCopyIcon fontSize="small" />
                    </IconButton>
                  </InputAdornment>
                ),
              },
            }}
          />
          <FormControlLabel
            control={<Switch checked={onSheet} onChange={(e) => set({ onSheet: e.target.checked })} />}
            label="Aufs Barcode-Blatt"
            sx={{ minHeight: 44 }}
          />
          {onRule && (
            <Line
              title="Nachkauf-Regel"
              text={
                tracked
                  ? `Bei weniger als ${tracked.min_quantity} auf ${tracked.target_quantity} auffüllen`
                  : "Wird nicht von selbst nachgekauft"
              }
            >
              <Button variant="outlined" onClick={() => onRule(item.barcode)} sx={{ minHeight: 44, flexShrink: 0 }}>
                {tracked ? "Ändern" : "Einrichten"}
              </Button>
            </Line>
          )}
        </Box>
      </DialogContent>
      <DialogActions sx={{ px: { xs: 2, sm: 3 }, py: 1.5 }}>
        <Button
          color="error"
          startIcon={<DeleteOutlineIcon />}
          onClick={() => run(async () => (await onDelete(item)) && onClose())}
          disabled={busy}
          sx={{ minHeight: 44, mr: "auto" }}
        >
          Löschen
        </Button>
        <Button
          variant="contained"
          onClick={() => run(save)}
          disabled={!changed || badName || badCategory || badAmount || busy}
          sx={{ minHeight: 44 }}
        >
          Speichern
        </Button>
      </DialogActions>
    </Dialog>
  );
};

export default ItemSheet;
