import { AppBar, IconButton, Toolbar, Typography } from "@mui/material";
import ArrowBackIcon from "@mui/icons-material/ArrowBack";
import CloseIcon from "@mui/icons-material/Close";
import RefreshIcon from "@mui/icons-material/Refresh";
import { useLocation, useNavigate } from "react-router-dom";
import { areaFor, moreItemFor, samePage, SCAN_PATH, titleFor } from "../../routes";
import { useRefresh } from "../RefreshProvider";
import AreaTabs from "./AreaTabs";
import { historyIndex, useLeave } from "./LeaveGuard";

const TARGET = { width: 44, height: 44 } as const;

/** Back to the page the person came from; to `fallback` when the app was
 *  opened on this one. */
const useGoBack = () => {
  const navigate = useNavigate();
  const leave = useLeave();
  return (fallback: string) => {
    // "Back" asks by itself when something is unsaved.
    if (historyIndex()) navigate(-1);
    else leave(() => navigate(fallback, { replace: true }));
  };
};

/** Where the person is, and "Aktualisieren"; below it the area's tabs. */
const TopBar = () => {
  const { pathname } = useLocation();
  const goBack = useGoBack();
  const { refreshAll, refreshing, canRefresh } = useRefresh();
  const area = areaFor(pathname);
  return (
    <AppBar
      position="static"
      elevation={0}
      sx={{
        pt: "env(safe-area-inset-top)",
        bgcolor: "background.paper",
        color: "text.primary",
        borderBottom: 1,
        borderColor: "divider",
      }}
    >
      <Toolbar disableGutters sx={{ px: { xs: 2, md: 3 } }}>
        {moreItemFor(pathname) && (
          <IconButton
            color="inherit"
            edge="start"
            aria-label="Zurück"
            onClick={() => goBack("/mehr")}
            sx={{ ...TARGET, mr: 0.5, display: { md: "none" } }}
          >
            <ArrowBackIcon />
          </IconButton>
        )}
        <Typography variant="h6" component="h1" noWrap sx={{ flexGrow: 1, fontWeight: 700 }}>
          {titleFor(pathname)}
        </Typography>
        {samePage(pathname, SCAN_PATH) ? (
          <IconButton color="inherit" edge="end" aria-label="Schließen" onClick={() => goBack("/")} sx={TARGET}>
            <CloseIcon />
          </IconButton>
        ) : (
          <IconButton
            color="inherit"
            edge="end"
            aria-label="Aktualisieren"
            title="Aktualisieren"
            onClick={() => refreshAll()}
            disabled={!canRefresh || refreshing}
            sx={{
              ...TARGET,
              "@keyframes refresh-spin": {
                from: { transform: "rotate(0deg)" },
                to: { transform: "rotate(360deg)" },
              },
              ...(refreshing && {
                "& svg": { animation: "refresh-spin 0.8s linear infinite" },
              }),
            }}
          >
            <RefreshIcon />
          </IconButton>
        )}
      </Toolbar>
      {area?.tabs && <AreaTabs area={area} />}
    </AppBar>
  );
};

export default TopBar;
