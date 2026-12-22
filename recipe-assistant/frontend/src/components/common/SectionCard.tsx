import type { ReactNode } from "react";
import { Box, Paper, Typography } from "@mui/material";

type Props = {
  title?: string;
  icon?: ReactNode;
  /** At the right end of the header: a button or a value. */
  action?: ReactNode;
  /** Less room around the content. */
  dense?: boolean;
  children: ReactNode;
};

/** A bordered card with a small header: the frame every section sits in. */
const SectionCard = ({ title, icon, action, dense, children }: Props) => (
  <Paper variant="outlined" sx={{ p: dense ? 1.5 : 2, borderRadius: 2, minWidth: 0 }}>
    {(title || icon || action) && (
      <Box sx={{ display: "flex", alignItems: "center", gap: 0.5, mb: 1 }}>
        {icon && (
          <Box sx={{ display: "flex", color: "text.secondary", "& .MuiSvgIcon-root": { fontSize: 18 } }}>
            {icon}
          </Box>
        )}
        <Typography variant="subtitle2" color="text.secondary" sx={{ flex: 1, minWidth: 0 }}>
          {title}
        </Typography>
        {action}
      </Box>
    )}
    {children}
  </Paper>
);

export default SectionCard;
