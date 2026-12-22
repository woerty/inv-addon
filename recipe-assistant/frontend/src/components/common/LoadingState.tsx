import { Box, CircularProgress } from "@mui/material";

/** Something is on its way: a centered spinner where the content will be. */
const LoadingState = () => (
  <Box sx={{ display: "flex", justifyContent: "center", py: 4 }}>
    <CircularProgress aria-label="Wird geladen" />
  </Box>
);

export default LoadingState;
