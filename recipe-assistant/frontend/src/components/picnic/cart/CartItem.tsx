import { useState } from "react";
import { Box, ButtonBase, IconButton, Typography } from "@mui/material";
import DeleteOutlineIcon from "@mui/icons-material/DeleteOutline";
import type { CartItem as CartItemType } from "../../../types";
import { errorText, formatPrice, isUndeliverable } from "../../../utils/format";
import PicnicImage from "../../common/PicnicImage";
import QuantityStepper from "../../common/QuantityStepper";
import { useNotification } from "../../NotificationProvider";

interface CartItemProps {
  item: CartItemType;
  /** An order uses the cart: nothing can be changed. */
  locked: boolean;
  onAdd: (picnicId: string, count: number) => Promise<void>;
  onRemove: (picnicId: string, count: number) => Promise<void>;
  onClick: (picnicId: string) => void;
}

export default function CartItem({ item, locked, onAdd, onRemove, onClick }: CartItemProps) {
  const { notify } = useNotification();
  const [busy, setBusy] = useState(false);
  const gone = isUndeliverable(item.price_cents);
  const disabled = busy || locked;

  const change = async (request: () => Promise<void>) => {
    setBusy(true);
    try {
      await request();
    } catch (e) {
      notify(errorText(e, "Der Warenkorb ließ sich nicht ändern."), "error");
    } finally {
      setBusy(false);
    }
  };

  return (
    <Box sx={{ py: 1, borderBottom: 1, borderColor: "divider" }}>
      <Box sx={{ display: "flex", alignItems: "flex-start", gap: 1.5 }}>
        <ButtonBase
          onClick={() => onClick(item.picnic_id)}
          sx={{ flex: 1, minWidth: 0, minHeight: 48, gap: 1.5, justifyContent: "flex-start", textAlign: "left", borderRadius: 1 }}
        >
          <PicnicImage imageId={item.image_id} size={48} />
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Typography variant="body2" sx={{ fontWeight: 600, overflowWrap: "anywhere" }}>
              {item.name}
            </Typography>
            <Typography variant="caption" color="text.secondary">
              {[item.unit_quantity, !gone && formatPrice(item.price_cents)].filter(Boolean).join(" · ")}
            </Typography>
          </Box>
        </ButtonBase>
        {!gone && (
          <Typography variant="body2" sx={{ fontWeight: 600, flexShrink: 0, pt: 0.25 }}>
            {formatPrice(item.total_price_cents)}
          </Typography>
        )}
      </Box>
      <Box sx={{ display: "flex", alignItems: "center", gap: 1, minHeight: 44, pl: 7.5 }}>
        <Typography variant="body2" color="warning.main" sx={{ flex: 1, minWidth: 0, lineHeight: 1.3 }}>
          {gone && "Für dieses Lieferfenster nicht lieferbar"}
        </Typography>
        <IconButton
          aria-label={`${item.name} aus dem Warenkorb nehmen`}
          title="Aus dem Warenkorb nehmen"
          disabled={disabled}
          onClick={() => change(() => onRemove(item.picnic_id, item.quantity))}
          sx={{ width: 44, height: 44, color: gone ? "warning.main" : "text.secondary" }}
        >
          <DeleteOutlineIcon fontSize="small" />
        </IconButton>
        <QuantityStepper
          value={item.quantity}
          disabled={disabled}
          onChange={(next) =>
            change(() => (next > item.quantity ? onAdd(item.picnic_id, 1) : onRemove(item.picnic_id, 1)))
          }
        />
      </Box>
    </Box>
  );
}
