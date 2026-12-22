import { useEffect, useState } from "react";
import {
  Box, Button, Chip, Dialog, DialogContent, DialogTitle, IconButton, Stack, Typography,
} from "@mui/material";
import CloseIcon from "@mui/icons-material/Close";
import RepeatIcon from "@mui/icons-material/Repeat";
import { usePicnicProduct } from "../../../hooks/usePicnicProduct";
import type { PicnicSearchResult } from "../../../types";
import { errorText, formatPrice, formatUnitPrice, isUndeliverable } from "../../../utils/format";
import EmptyState from "../../common/EmptyState";
import ErrorState from "../../common/ErrorState";
import LoadingState from "../../common/LoadingState";
import PicnicImage from "../../common/PicnicImage";
import QuantityStepper from "../../common/QuantityStepper";
import { useNotification } from "../../NotificationProvider";
import QuantityChips from "../QuantityChips";

interface ProductDetailModalProps {
  picnicId: string | null;
  /** Another one: the product is read again (it has a rule now). */
  version: number;
  /** How many of it are in the cart; undefined while the cart is not known. */
  inCart: number | undefined;
  onClose: () => void;
  onCartAdd: (picnicId: string, count: number) => Promise<void>;
  onCartRemove: (picnicId: string, count: number) => Promise<void>;
  onSubscribe: (product: PicnicSearchResult) => void;
}

export default function ProductDetailModal({
  picnicId, version, inCart: known, onClose, onCartAdd, onCartRemove, onSubscribe,
}: ProductDetailModalProps) {
  const { notify } = useNotification();
  const { product, loading, error, load } = usePicnicProduct();
  const [addQty, setAddQty] = useState(1);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (picnicId) { load(picnicId); setAddQty(1); }
  }, [picnicId, version, load]);

  const inCart = known ?? product?.in_cart ?? 0;

  const changeCart = async (change: typeof onCartAdd, count: number) => {
    if (!product) return;
    setBusy(true);
    try {
      await change(product.picnic_id, count);
    } catch (e) {
      notify(errorText(e, "Der Warenkorb ließ sich nicht ändern."), "error");
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={!!picnicId} onClose={onClose} maxWidth="sm" fullWidth>
      <DialogTitle sx={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
        {product?.name ?? "Produkt"}
        <IconButton onClick={onClose} aria-label="Schließen" sx={{ width: 44, height: 44, mr: -1 }}><CloseIcon /></IconButton>
      </DialogTitle>
      <DialogContent>
        {loading ? (
          <LoadingState />
        ) : error ? (
          <ErrorState message={error} onRetry={() => picnicId && load(picnicId)} />
        ) : product ? (
          <Stack spacing={2}>
            {product.image_id && <PicnicImage imageId={product.image_id} size="large" />}
            <Stack direction="row" spacing={1} alignItems="baseline">
              {isUndeliverable(product.price_cents) ? (
                <Typography color="warning.main">Für dieses Lieferfenster nicht lieferbar</Typography>
              ) : (
                product.price_cents != null && <Typography variant="h6">{formatPrice(product.price_cents)}</Typography>
              )}
              {product.unit_quantity && <Typography variant="body2" color="text.secondary">{product.unit_quantity}</Typography>}
            </Stack>
            <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: "wrap", "&:empty": { display: "none" } }}>
              <QuantityChips
                size="medium"
                inCart={inCart}
                onOrder={product.on_order}
                inInventory={product.inventory_quantity}
              />
            </Stack>
            {product.description && <Typography variant="body2" color="text.secondary">{product.description}</Typography>}
            {product.bundles.length > 1 && (
              <Box sx={{ bgcolor: "action.hover", borderRadius: 1, p: 1.5 }}>
                <Typography variant="subtitle2" gutterBottom>Bündel-Bonus</Typography>
                <Stack spacing={0.5}>
                  {product.bundles.map((b) => (
                    <Stack key={b.picnic_id} direction="row" alignItems="center" spacing={1}>
                      <Typography variant="body2" sx={{ minWidth: 28, fontWeight: 600 }}>{b.quantity}×</Typography>
                      <Typography variant="body2" color="text.secondary">{formatUnitPrice(b.unit_price_cents)}/St.</Typography>
                      {b.total_price_cents != null && !isUndeliverable(b.unit_price_cents) && (
                        <Typography variant="body2">· {formatPrice(b.total_price_cents)}</Typography>
                      )}
                      {b.savings_text && (
                        <Chip label={b.savings_text} size="small" color="error" sx={{ ml: "auto" }} />
                      )}
                    </Stack>
                  ))}
                </Stack>
              </Box>
            )}
            {/* The same row before and after the first one: nothing jumps. */}
            <Box sx={{ display: "flex", alignItems: "center", gap: 1.5, minHeight: 48 }}>
              {inCart > 0 ? (
                <>
                  <Typography sx={{ flex: 1 }}>Im Warenkorb</Typography>
                  <QuantityStepper
                    size="medium"
                    value={inCart}
                    disabled={busy}
                    onChange={(next) => changeCart(next > inCart ? onCartAdd : onCartRemove, 1)}
                  />
                </>
              ) : (
                <>
                  <QuantityStepper size="medium" value={addQty} onChange={setAddQty} min={1} disabled={busy} />
                  <Button
                    variant="contained"
                    onClick={() => changeCart(onCartAdd, addQty)}
                    disabled={busy}
                    sx={{ flex: 1, minHeight: 48 }}
                  >
                    In den Warenkorb
                  </Button>
                </>
              )}
            </Box>
            {product.is_subscribed ? (
              <Chip icon={<RepeatIcon />} label="Nachkauf-Regel eingerichtet" color="success" />
            ) : (
              <Button variant="outlined" startIcon={<RepeatIcon />} onClick={() => onSubscribe(product)} sx={{ minHeight: 44 }}>
                Nachkauf einrichten
              </Button>
            )}
          </Stack>
        ) : (
          <EmptyState title="Produkt nicht gefunden" />
        )}
      </DialogContent>
    </Dialog>
  );
}
