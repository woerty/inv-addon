import { useLayoutEffect, useRef, type ReactNode } from "react";
import { Box } from "@mui/material";

/** For the box around a page with an ActionBar: it fills the screen (less the
 *  top bar with its tabs and the room around a page), so that the bar stays
 *  where it is however little stands above it. */
export const FULL_PAGE = {
  display: "flex",
  flexDirection: "column",
  minHeight: {
    xs: "calc(100dvh - var(--bottom-inset, 0px) - env(safe-area-inset-top, 0px) - 137px)",
    sm: "calc(100dvh - var(--bottom-inset, 0px) - env(safe-area-inset-top, 0px) - 145px)",
    md: "calc(100dvh - var(--bottom-inset, 0px) - env(safe-area-inset-top, 0px) - 161px)",
  },
} as const;

/** What the page is for, always in reach: at the lower edge of the screen,
 *  above the navigation, however long the page is. It grows upwards, so what
 *  is to be tapped belongs at its end. Notices appear above it. */
const ActionBar = ({ children }: { children: ReactNode }) => {
  const box = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const bar = box.current;
    const { style } = document.documentElement;
    if (!bar) return;
    const measure = () => style.setProperty("--action-bar", `${bar.offsetHeight}px`);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(bar);
    return () => {
      observer.disconnect();
      style.removeProperty("--action-bar");
    };
  }, []);
  return (
    <Box
      ref={box}
      sx={{
        position: "sticky",
        bottom: "var(--bottom-inset, 0px)",
        zIndex: 2,
        mt: "auto",
        mx: { xs: -2, md: 0 },
        mb: { xs: -2, md: -3 },
        px: { xs: 2, md: 0 },
        py: 1.5,
        bgcolor: "background.default",
        borderTop: 1,
        borderColor: "divider",
      }}
    >
      {children}
    </Box>
  );
};

export default ActionBar;
