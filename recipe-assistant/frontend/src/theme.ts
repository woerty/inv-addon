import { createTheme } from "@mui/material";

// Every color of the app stands in this file; components use the theme
// ("background.tile", "error.main", alpha(theme.palette…)) or an export below.

declare module "@mui/material/styles" {
  interface TypeBackground {
    /** A small dark block on a card: plan entry, dish, chat bubble. */
    tile: string;
    tileHover: string;
    /** Behind Picnic's product pictures. They are transparent; a near-white
     *  tile looked glaring on the dark theme, so it is a soft neutral gray,
     *  still light enough to keep dark product details legible. */
    picture: string;
  }
}

export const theme = createTheme({
  palette: {
    // Hardcoded to match Home Assistant's default DARK theme. The add-on is
    // shown through HA Ingress in an iframe, which cannot inherit HA's live
    // theme CSS variables, so we mirror HA's default-dark tokens here.
    mode: "dark",
    primary: { main: "#03a9f4", light: "#b3e5fc", dark: "#0288d1" },
    secondary: { main: "#ff9800", light: "#ffb74d", dark: "#f57c00" },
    success: { main: "#43a047" },
    warning: { main: "#ffa600" },
    error: { main: "#db4437" },
    info: { main: "#039be5" },
    background: {
      default: "#111111",
      paper: "#1c1c1c",
      tile: "#2a2a2a",
      tileHover: "#333333",
      picture: "#d6d8db",
    },
    text: {
      primary: "#e1e1e1",
      secondary: "#9b9b9b",
    },
    divider: "rgba(225, 225, 225, 0.12)",
  },
  typography: {
    // No font is shipped with the add-on: the device's own.
    fontFamily: 'system-ui, -apple-system, "Segoe UI", Roboto, sans-serif',
    h4: { fontWeight: 700 },
    h5: { fontWeight: 600 },
    h6: { fontWeight: 600 },
    subtitle2: { fontWeight: 600, textTransform: "uppercase" as const, fontSize: "0.75rem", letterSpacing: "0.08em" },
  },
  shape: { borderRadius: 12 },
  components: {
    MuiPaper: {
      defaultProps: { elevation: 0 },
      styleOverrides: {
        root: { backgroundImage: "none" },
        outlined: ({ theme }) => ({ borderColor: theme.palette.divider }),
      },
    },
    MuiButton: {
      styleOverrides: {
        root: { textTransform: "none" as const, fontWeight: 600, borderRadius: 8 },
      },
    },
    MuiChip: {
      styleOverrides: {
        root: { fontWeight: 600 },
      },
    },
    MuiDialog: {
      styleOverrides: {
        // The page reaches under a phone's notch and home strip (index.html).
        paperFullScreen: {
          paddingTop: "env(safe-area-inset-top)",
          paddingBottom: "env(safe-area-inset-bottom)",
          paddingLeft: "env(safe-area-inset-left)",
          paddingRight: "env(safe-area-inset-right)",
        },
      },
    },
    MuiTableCell: {
      styleOverrides: {
        head: ({ theme }) => ({ fontWeight: 700, backgroundColor: theme.palette.action.hover }),
      },
    },
    MuiToggleButton: {
      styleOverrides: {
        root: { textTransform: "none" as const, fontWeight: 600 },
      },
    },
  },
});

/** Series colors for the charts, in order; a single series takes the first. */
export const chartColors = ["#5c6bc0", "#26a69a", "#ff9800", "#ef5350", "#ab47bc", "#42a5f5"] as const;

/** One per person, in order. Distinct on the dark theme, and from the orange
 *  used for proposals; light enough for dark text on top. */
export const PERSON_COLORS = [
  "#4fc3f7",
  "#aed581",
  "#f48fb1",
  "#ce93d8",
  "#fff176",
  "#80cbc4",
  "#ef9a9a",
  "#9fa8da",
] as const;

/** The iPad scan station: read from across the kitchen, so stronger than the
 *  rest of the app. */
export const scanStationColors = {
  background: "#121212",
  header: "#1e1e1e",
  idle: "#333333",
  add: { main: "#2e7d32", dark: "#1b5e20", faint: "rgba(46, 125, 50, 0.1)" },
  remove: { main: "#d32f2f", dark: "#b71c1c", faint: "rgba(211, 47, 47, 0.1)" },
  cameraButton: "rgba(255, 255, 255, 0.2)",
  cameraButtonHover: "rgba(255, 255, 255, 0.4)",
} as const;
