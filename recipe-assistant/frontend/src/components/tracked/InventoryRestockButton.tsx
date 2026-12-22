import { Chip, IconButton, Tooltip } from "@mui/material";
import AddAlertIcon from "@mui/icons-material/AddAlert";
import type { TrackedProduct } from "../../types";

type Props = {
  tracked?: TrackedProduct;
  onClick: () => void;
};

const InventoryRestockButton = ({ tracked, onClick }: Props) => {
  if (!tracked) {
    return (
      <Tooltip title="Nachkauf einrichten">
        <IconButton onClick={onClick} aria-label="Nachkauf einrichten" sx={{ width: 44, height: 44 }}>
          <AddAlertIcon fontSize="small" color="disabled" />
        </IconButton>
      </Tooltip>
    );
  }

  const label = `${tracked.current_quantity} / ${tracked.min_quantity}`;
  const color = tracked.below_threshold ? "error" : "success";

  return (
    <Tooltip
      title={`Nachkaufen, sobald weniger als ${tracked.min_quantity} da sind, auffüllen auf ${tracked.target_quantity}`}
    >
      <Chip
        label={label}
        color={color}
        size="small"
        onClick={onClick}
        clickable
        // Drawn 24 px high, 44 px to tap.
        sx={{ "&::after": { content: '""', position: "absolute", inset: "-10px 0" } }}
      />
    </Tooltip>
  );
};

export default InventoryRestockButton;
