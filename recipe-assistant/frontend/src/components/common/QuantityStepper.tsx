import { Box, IconButton, Typography } from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import RemoveIcon from "@mui/icons-material/Remove";

type Props = {
  value: number;
  /** The next value, always one more or one less. */
  onChange: (value: number) => void;
  min?: number;
  max?: number;
  /** "small" for rows of a list, "medium" where it stands alone. */
  size?: "small" | "medium";
  disabled?: boolean;
};

/** Drawn 30 px, but a finger may land 7 px beside it: 44 px to tap. */
const SMALL_BUTTON = {
  width: 30,
  height: 30,
  "&::after": { content: '""', position: "absolute", top: -7, right: -7, bottom: -7, left: -7 },
} as const;
const MEDIUM_BUTTON = { width: 44, height: 44 } as const;

/** − n +  */
const QuantityStepper = ({
  value,
  onChange,
  min = 0,
  max = Number.POSITIVE_INFINITY,
  size = "small",
  disabled = false,
}: Props) => {
  const small = size === "small";
  const button = small ? SMALL_BUTTON : MEDIUM_BUTTON;
  const icon = small ? "small" : "medium";
  return (
    <Box sx={{ display: "inline-flex", alignItems: "center", flexShrink: 0 }}>
      <IconButton
        size={size}
        color={small ? "default" : "primary"}
        sx={button}
        aria-label="weniger"
        disabled={disabled || value <= min}
        onClick={() => onChange(value - 1)}
      >
        <RemoveIcon fontSize={icon} />
      </IconButton>
      <Typography
        variant={small ? "body2" : "h6"}
        component="span"
        aria-live="polite"
        sx={{ minWidth: small ? 28 : 44, textAlign: "center", fontWeight: 600 }}
      >
        {value}
      </Typography>
      <IconButton
        size={size}
        color={small ? "default" : "primary"}
        sx={button}
        aria-label="mehr"
        disabled={disabled || value >= max}
        onClick={() => onChange(value + 1)}
      >
        <AddIcon fontSize={icon} />
      </IconButton>
    </Box>
  );
};

export default QuantityStepper;
