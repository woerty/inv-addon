import type { ReactNode } from "react";
import {
  Box,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  Typography,
  useMediaQuery,
  type DialogProps,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";
import CloseIcon from "@mui/icons-material/Close";
import { useCloseOnBack } from "../../hooks/useCloseOnBack";

type Props = {
  open: boolean;
  title: ReactNode;
  /** Small, under the title. */
  subtitle?: ReactNode;
  /** Beside the title, a chip for example. */
  badge?: ReactNode;
  onClose: () => void;
  /** Something is being written: a tap beside the dialog must not drop it. */
  keepOpen?: boolean;
  maxWidth?: DialogProps["maxWidth"];
  /** The buttons at the lower edge, always in sight. */
  actions?: ReactNode;
  children: ReactNode;
};

/** The dialogs of the meal pages: on a phone they fill the screen, with the
 *  title and the buttons staying put while the middle scrolls. */
const PlannerDialog = ({
  open,
  title,
  subtitle,
  badge,
  onClose,
  keepOpen = false,
  maxWidth = "xs",
  actions,
  children,
}: Props) => {
  const theme = useTheme();
  const phone = useMediaQuery(theme.breakpoints.down("sm"), { noSsr: true });
  useCloseOnBack(open, onClose);
  return (
    <Dialog
      open={open}
      onClose={(_, reason) => {
        if (!keepOpen || reason !== "backdropClick") onClose();
      }}
      fullScreen={phone}
      fullWidth
      maxWidth={maxWidth}
    >
      <DialogTitle component="div" sx={{ display: "flex", alignItems: "flex-start", gap: 1, py: 1, pl: { xs: 2, sm: 3 }, pr: 1 }}>
        <Box sx={{ flex: 1, minWidth: 0, py: 1 }}>
          <Typography
            variant="h6"
            component="h2"
            sx={{ fontSize: "1.125rem", lineHeight: 1.35, overflowWrap: "anywhere", hyphens: "auto" }}
          >
            {title}
          </Typography>
          {subtitle && (
            <Typography variant="body2" color="text.secondary">
              {subtitle}
            </Typography>
          )}
        </Box>
        {badge && <Box sx={{ py: 1.25 }}>{badge}</Box>}
        <IconButton onClick={onClose} aria-label="Schließen" sx={{ width: 44, height: 44 }}>
          <CloseIcon />
        </IconButton>
      </DialogTitle>
      <DialogContent dividers sx={{ px: { xs: 2, sm: 3 } }}>
        {children}
      </DialogContent>
      {actions && (
        <DialogActions sx={{ px: { xs: 2, sm: 3 }, py: 1, "& .MuiButton-root": { minHeight: 44 } }}>{actions}</DialogActions>
      )}
    </Dialog>
  );
};

export default PlannerDialog;
