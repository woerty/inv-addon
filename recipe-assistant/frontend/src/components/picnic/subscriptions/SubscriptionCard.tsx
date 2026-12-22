import { Box, ButtonBase, Chip, IconButton, Typography } from "@mui/material";
import DeleteOutlineIcon from "@mui/icons-material/DeleteOutline";
import type { TrackedProduct } from "../../../types";
import PicnicImage from "../../common/PicnicImage";
import QuantityChips from "../QuantityChips";

interface SubscriptionCardProps {
  item: TrackedProduct;
  inCart: number;
  onOrder: number;
  onEdit: (item: TrackedProduct) => void;
  onDelete: (item: TrackedProduct) => void;
}

/** A restock rule: a tap changes it. */
export default function SubscriptionCard({ item, inCart, onOrder, onEdit, onDelete }: SubscriptionCardProps) {
  const name = item.picnic_name || item.name;
  return (
    <Box sx={{ display: "flex", alignItems: "center", gap: 0.5, borderBottom: 1, borderColor: "divider" }}>
      <ButtonBase
        onClick={() => onEdit(item)}
        aria-label={`${name}: Regel ändern`}
        sx={{ flex: 1, minWidth: 0, minHeight: 72, py: 1, gap: 1.5, justifyContent: "flex-start", textAlign: "left", borderRadius: 1 }}
      >
        <PicnicImage imageId={item.picnic_image_id} size={48} />
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography variant="body2" sx={{ fontWeight: 600, overflowWrap: "anywhere" }}>
            {name}
          </Typography>
          <Typography variant="body2" color="text.secondary">
            {item.current_quantity} da · mindestens {item.min_quantity}, auffüllen auf {item.target_quantity}
          </Typography>
          <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.5, mt: 0.5, "&:empty": { display: "none" } }}>
            {item.below_threshold && <Chip label="Unter der Mindestmenge" size="small" color="warning" />}
            <QuantityChips inCart={inCart} onOrder={onOrder} />
          </Box>
        </Box>
      </ButtonBase>
      <IconButton
        onClick={() => onDelete(item)}
        aria-label={`${name}: Regel löschen`}
        title="Regel löschen"
        sx={{ width: 44, height: 44, color: "text.secondary" }}
      >
        <DeleteOutlineIcon fontSize="small" />
      </IconButton>
    </Box>
  );
}
