import { useEffect, useState } from "react";
import { Box } from "@mui/material";
import { useLocation } from "react-router-dom";
import { useNavBadges } from "../../hooks/useNavBadges";
import { AREAS, areaFor } from "../../routes";
import NavTarget from "./NavTarget";

/** Height of the bar without the phone's own strip below it. */
export const BOTTOM_NAV_HEIGHT = 60;

/** Less than this is a browser bar that came or went, not a keyboard. */
const KEYBOARD_MIN_HEIGHT = 150;

const isTyping = () => {
  const element = document.activeElement;
  return element instanceof HTMLElement && (element.isContentEditable || /^(INPUT|TEXTAREA)$/.test(element.tagName));
};

/** The phone's keyboard is open. Some phones keep the page's height and lay
 *  the keyboard over it, others (the Home Assistant app on Android) make the
 *  page smaller, and the bar would jump up above the keyboard. */
export const useKeyboardOpen = (): boolean => {
  const [open, setOpen] = useState(false);
  useEffect(() => {
    const viewport = window.visualViewport;
    // Zooming in makes the visible part smaller too; that is not a keyboard.
    const visible = () => (viewport ? viewport.height * viewport.scale : window.innerHeight);
    let width = window.innerWidth;
    let full = visible();
    const update = () => {
      if (window.innerWidth !== width) {
        width = window.innerWidth; // turned: heights from before say nothing
        full = 0;
      }
      full = Math.max(full, visible());
      setOpen(isTyping() && full - visible() > KEYBOARD_MIN_HEIGHT);
    };
    window.addEventListener("resize", update);
    viewport?.addEventListener("resize", update);
    document.addEventListener("focusin", update);
    return () => {
      window.removeEventListener("resize", update);
      viewport?.removeEventListener("resize", update);
      document.removeEventListener("focusin", update);
    };
  }, []);
  return open;
};

/** Below `md`: the five areas, fixed at the bottom of the screen. */
const BottomNav = ({ hidden }: { hidden: boolean }) => {
  const { pathname } = useLocation();
  const badges = useNavBadges();
  const current = areaFor(pathname);
  return (
    <Box
      component="nav"
      aria-label="Hauptnavigation"
      sx={{
        display: { xs: hidden ? "none" : "flex", md: "none" },
        position: "fixed",
        left: 0,
        right: 0,
        bottom: 0,
        zIndex: "appBar",
        pl: "env(safe-area-inset-left)",
        pr: "env(safe-area-inset-right)",
        pb: "env(safe-area-inset-bottom)",
        bgcolor: "background.paper",
        borderTop: 1,
        borderColor: "divider",
      }}
    >
      {AREAS.map(({ id, label, icon, path, badge }) => (
        <Box key={id} sx={{ flex: "1 1 0", minWidth: 0, display: "flex", height: BOTTOM_NAV_HEIGHT - 1 }}>
          <NavTarget
            to={path}
            label={label}
            icon={icon}
            active={id === current?.id}
            badge={badge}
            badges={badges}
          />
        </Box>
      ))}
    </Box>
  );
};

export default BottomNav;
