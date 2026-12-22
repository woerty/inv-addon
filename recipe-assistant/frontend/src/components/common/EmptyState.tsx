import type { ReactNode } from "react";
import { Box, Typography } from "@mui/material";

type Props = {
  icon?: ReactNode;
  title: string;
  text?: ReactNode;
  /** What to do about it, usually a button. */
  action?: ReactNode;
};

/** There is nothing here (yet), and what would change that. */
const EmptyState = ({ icon, title, text, action }: Props) => (
  <Box sx={{ py: 4, px: 2, textAlign: "center", color: "text.secondary" }}>
    {icon && (
      <Box sx={{ display: "flex", justifyContent: "center", mb: 1, "& .MuiSvgIcon-root": { fontSize: 40 } }}>
        {icon}
      </Box>
    )}
    <Typography>{title}</Typography>
    {text && (
      <Typography variant="body2" sx={{ mt: 0.5, mx: "auto", maxWidth: 440 }}>
        {text}
      </Typography>
    )}
    {action && <Box sx={{ mt: 2 }}>{action}</Box>}
  </Box>
);

export default EmptyState;
