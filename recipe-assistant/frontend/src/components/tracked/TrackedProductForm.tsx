import { useEffect, useState, type FormEvent } from "react";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  TextField,
  Typography,
} from "@mui/material";
import { useCloseOnBack } from "../../hooks/useCloseOnBack";
import { useResolvePreview } from "../../hooks/useTrackedProducts";
import { errorText } from "../../utils/format";
import ErrorState from "../common/ErrorState";
import PicnicImage from "../common/PicnicImage";
import type {
  PicnicSearchResult,
  TrackedProduct,
  TrackedProductCreate,
  TrackedProductUpdate,
} from "../../types";

type Mode = "create" | "edit";

type Props = {
  open: boolean;
  mode: Mode;
  /** A new rule for an article of the stock: Picnic is asked for its product. */
  initialBarcode?: string;
  /** Its name, shown until Picnic's is known. */
  initialName?: string;
  /** A new rule for a product found at Picnic. */
  product?: PicnicSearchResult;
  existing?: TrackedProduct;
  onClose: () => void;
  onSubmitCreate: (data: TrackedProductCreate) => Promise<void>;
  onSubmitUpdate?: (barcode: string, data: TrackedProductUpdate) => Promise<void>;
};

/** A typed whole number; null for anything else. */
const readCount = (text: string): number | null => (/^\d{1,4}$/.test(text.trim()) ? Number(text) : null);

/** The restock rule of a product: from which stock it is bought again, and how
 *  many there shall be then. The one form for every way to get here. */
const TrackedProductForm = ({
  open,
  mode,
  initialBarcode = "",
  initialName,
  product,
  existing,
  onClose,
  onSubmitCreate,
  onSubmitUpdate,
}: Props) => {
  const [minText, setMinText] = useState("1");
  const [targetText, setTargetText] = useState("4");
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const { preview, loading: resolving, resolve, clear } = useResolvePreview();

  useEffect(() => {
    if (!open) return;
    setMinText(String(existing?.min_quantity ?? 1));
    setTargetText(String(existing?.target_quantity ?? 4));
    setSubmitError(null);
    clear();
    if (mode === "create" && !product && initialBarcode.trim()) void resolve(initialBarcode.trim());
  }, [open, mode, existing, product, initialBarcode, resolve, clear]);

  const min = readCount(minText);
  const target = readCount(targetText);
  const tooSmall = min !== null && target !== null && target < min;
  const known = mode === "edit" || !!product || preview?.resolved === true;
  const canSubmit = known && !submitting && min !== null && target !== null && target > 0 && !tooSmall;

  const shown = existing
    ? { name: existing.picnic_name || existing.name, unit: existing.picnic_unit_quantity, image: existing.picnic_image_id }
    : product
      ? { name: product.name, unit: product.unit_quantity, image: product.image_id }
      : preview?.resolved
        ? { name: preview.picnic_name, unit: preview.picnic_unit_quantity, image: preview.picnic_image_id }
        : { name: initialName ?? `Barcode ${initialBarcode}`, unit: null, image: null };

  const handleSubmit = async (event: FormEvent) => {
    event.preventDefault();
    if (!canSubmit || min === null || target === null) return;
    const amounts = { min_quantity: min, target_quantity: target };
    setSubmitError(null);
    setSubmitting(true);
    try {
      if (mode === "edit") {
        if (existing) await onSubmitUpdate?.(existing.barcode, amounts);
      } else if (product) {
        await onSubmitCreate({ picnic_id: product.picnic_id, name: product.name, ...amounts });
      } else {
        await onSubmitCreate({ barcode: initialBarcode.trim(), ...amounts });
      }
      onClose();
    } catch (e) {
      setSubmitError(errorText(e, "Die Nachkauf-Regel ließ sich nicht speichern."));
    } finally {
      setSubmitting(false);
    }
  };

  const close = () => {
    if (!submitting) onClose();
  };
  useCloseOnBack(open, close);

  const field = { fullWidth: true, disabled: submitting, slotProps: { htmlInput: { inputMode: "numeric" } } } as const;

  return (
    <Dialog
      open={open}
      onClose={close}
      fullWidth
      maxWidth="xs"
      slotProps={{ paper: { component: "form", onSubmit: handleSubmit, noValidate: true } as object }}
    >
      <DialogTitle>{mode === "create" ? "Neue Nachkauf-Regel" : "Nachkauf-Regel ändern"}</DialogTitle>
      <DialogContent>
        <Box sx={{ display: "flex", alignItems: "center", gap: 1.5, mb: 2 }}>
          <PicnicImage imageId={shown.image} size={56} />
          <Box sx={{ minWidth: 0 }}>
            <Typography sx={{ fontWeight: 600, overflowWrap: "anywhere" }}>{shown.name}</Typography>
            <Typography variant="body2" color="text.secondary">
              {shown.unit}
            </Typography>
          </Box>
        </Box>

        {resolving && (
          <Box role="status" sx={{ display: "flex", alignItems: "center", gap: 1, mb: 2 }}>
            <CircularProgress size={16} />
            <Typography variant="body2">Picnic wird nach dem Barcode gefragt …</Typography>
          </Box>
        )}
        {!resolving && preview?.resolved === false && (
          <Box sx={{ mb: 2 }}>
            {preview.reason === "error" ? (
              <ErrorState message="Picnic ließ sich nicht fragen." onRetry={() => resolve(initialBarcode.trim())} />
            ) : (
              <Alert severity="warning">
                Picnic kennt diesen Barcode nicht. Lege die Regel stattdessen über „Picnic-Produkt suchen“ an.
              </Alert>
            )}
          </Box>
        )}

        <Box sx={{ display: "flex", gap: 1.5, pt: 1 }}>
          <TextField
            {...field}
            label="Mindestmenge"
            value={minText}
            onChange={(e) => setMinText(e.target.value)}
            error={min === null}
          />
          <TextField
            {...field}
            label="Zielmenge"
            value={targetText}
            onChange={(e) => setTargetText(e.target.value)}
            error={target === null || target === 0 || tooSmall}
          />
        </Box>
        <Typography variant="body2" color={tooSmall ? "error.main" : "text.secondary"} sx={{ mt: 1, minHeight: "2.9em" }}>
          {tooSmall
            ? "Die Zielmenge darf nicht kleiner als die Mindestmenge sein."
            : min === 0
              ? "Mit der Mindestmenge 0 wird nie nachgekauft."
              : min !== null && target !== null && target > 0
              ? `Sind weniger als ${min} da, legt die App so viele in den Warenkorb, dass es ${target} werden.`
              : "Bitte ganze Zahlen eintragen."}
        </Typography>

        {submitError && (
          <Box sx={{ mt: 1 }}>
            <ErrorState message={submitError} />
          </Box>
        )}
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} disabled={submitting} sx={{ minHeight: 44 }}>
          Abbrechen
        </Button>
        <Button type="submit" variant="contained" disabled={!canSubmit} sx={{ minHeight: 44 }}>
          {submitting ? <CircularProgress size={20} color="inherit" /> : "Speichern"}
        </Button>
      </DialogActions>
    </Dialog>
  );
};

export default TrackedProductForm;
