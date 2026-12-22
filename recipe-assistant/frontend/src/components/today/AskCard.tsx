import { Box, Paper, Typography } from "@mui/material";
import AutoAwesomeIcon from "@mui/icons-material/AutoAwesome";
import ChevronRightIcon from "@mui/icons-material/ChevronRight";
import { Link } from "react-router-dom";

/** One line that leads to the assistant. */
const AskCard = () => (
  <Paper
    variant="outlined"
    component={Link}
    to="/assistent"
    sx={{
      display: "flex",
      alignItems: "center",
      gap: 1.5,
      minHeight: 52,
      px: 2,
      borderRadius: 2,
      color: "text.secondary",
      textDecoration: "none",
      "&:hover": { color: "text.primary" },
      "&:focus-visible": { outline: "2px solid", outlineColor: "primary.main" },
    }}
  >
    <Box sx={{ color: "primary.main", lineHeight: 0 }}>
      <AutoAwesomeIcon fontSize="small" />
    </Box>
    <Typography sx={{ flex: 1, minWidth: 0 }}>Frag den Assistenten …</Typography>
    <ChevronRightIcon fontSize="small" />
  </Paper>
);

export default AskCard;
