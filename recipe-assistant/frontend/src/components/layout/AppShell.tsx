import { useLayoutEffect } from "react";
import { Box, GlobalStyles } from "@mui/material";
import { Outlet, useLocation, useNavigationType } from "react-router-dom";
import { useBadgeLoading } from "../../hooks/useNavBadges";
import { samePage, SCAN_PATH } from "../../routes";
import OrderWarning from "../picnic/OrderWarning";
import BottomNav, { BOTTOM_NAV_HEIGHT, useKeyboardOpen } from "./BottomNav";
import { LeaveGuardProvider } from "./LeaveGuard";
import NavRail from "./NavRail";
import TopBar from "./TopBar";

const PHONE_STRIP = "env(safe-area-inset-bottom, 0px)";

/** The frame around every page: navigation (a bar at the bottom of a phone, a
 *  rail at the left of anything wider), top bar and tabs.
 *
 *  `--bottom-inset` is how much of the screen's lower edge is taken. Whatever
 *  is fixed or sticky there keeps that distance:
 *  `bottom: "calc(var(--bottom-inset, 0px) + 16px)"`. */
const AppShell = () => {
  const { pathname } = useLocation();
  const navigationType = useNavigationType();
  const fullScreen = samePage(pathname, SCAN_PATH);
  const keyboardOpen = useKeyboardOpen();
  const barHeight = `calc(${BOTTOM_NAV_HEIGHT}px + ${PHONE_STRIP})`;
  useBadgeLoading();

  // The bar can be tapped from the end of a long list, and the next page
  // starts at its top. Going back is left to the browser. Only another page
  // counts, not a changed query.
  useLayoutEffect(() => {
    if (navigationType !== "POP") window.scrollTo(0, 0);
  }, [pathname]);

  return (
    <LeaveGuardProvider>
      <GlobalStyles
        styles={(theme) => ({
          ":root": {
            "--bottom-inset": fullScreen || keyboardOpen ? PHONE_STRIP : barHeight,
            [theme.breakpoints.up("md")]: { "--bottom-inset": PHONE_STRIP },
          },
        })}
      />
      <Box
        sx={{
          display: "flex",
          minHeight: "100vh",
          pl: "env(safe-area-inset-left)",
          pr: "env(safe-area-inset-right)",
        }}
      >
        {!fullScreen && <NavRail />}
        {/* Not the variable: the page must not jump when the keyboard opens. */}
        <Box sx={{ flex: 1, minWidth: 0, pb: { xs: fullScreen ? PHONE_STRIP : barHeight, md: PHONE_STRIP } }}>
          <TopBar />
          <main>
            <OrderWarning />
            <Outlet />
          </main>
        </Box>
      </Box>
      {!fullScreen && <BottomNav hidden={keyboardOpen} />}
    </LeaveGuardProvider>
  );
};

export default AppShell;
