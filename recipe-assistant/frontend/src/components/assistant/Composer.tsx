import { useEffect, useState, type KeyboardEvent, type ReactNode } from "react";
import { Box, Button, TextField } from "@mui/material";
import SendIcon from "@mui/icons-material/Send";
import StopIcon from "@mui/icons-material/Stop";
import { BOTTOM_NAV_HEIGHT } from "../layout/BottomNav";

/** As much as the backend takes. */
const MAX_CHARS = 4000;
/** Less is a bar of the browser. */
const KEYBOARD_MIN_HEIGHT = 100;

/** How much of the page's lower edge the phone's keyboard covers. Some phones make
 *  the page smaller instead: then it is 0. */
const useCovered = (): number => {
  const [covered, setCovered] = useState(0);
  useEffect(() => {
    const viewport = window.visualViewport;
    if (!viewport) return;
    const update = () => {
      const below = document.documentElement.clientHeight - viewport.height - viewport.offsetTop;
      // Zoomed in, the visible part is smaller too.
      setCovered(viewport.scale < 1.05 && below > KEYBOARD_MIN_HEIGHT ? Math.round(below) : 0);
    };
    viewport.addEventListener("resize", update);
    viewport.addEventListener("scroll", update);
    return () => {
      viewport.removeEventListener("resize", update);
      viewport.removeEventListener("scroll", update);
    };
  }, []);
  return covered;
};

/** Enter sends where there is a real keyboard; on a phone it is a new line. */
const hasKeyboard = () => window.matchMedia("(hover: hover) and (pointer: fine)").matches;

type Props = {
  draft: string;
  onDraft: (draft: string) => void;
  onSend: () => void;
  onStop: () => void;
  /** An answer is on its way: "Stopp" stands in the place of "Senden". */
  answering: boolean;
  canStop: boolean;
  /** What has to be said right above the input. */
  children?: ReactNode;
  /** There is nothing to ask here; only `children` is shown. */
  closed: boolean;
};

/** The input, always at the lower edge: above the navigation, and above the keyboard. */
const Composer = ({ draft, onDraft, onSend, onStop, answering, canStop, children, closed }: Props) => {
  const covered = useCovered();
  const handleKey = (event: KeyboardEvent) => {
    if (event.key !== "Enter" || event.shiftKey || event.nativeEvent.isComposing || !hasKeyboard()) return;
    event.preventDefault();
    if (!answering) onSend();
  };
  const button = { width: 92, height: 48, flexShrink: 0, px: 0 } as const;
  return (
    <Box
      sx={{
        position: "sticky",
        bottom: `calc(var(--bottom-inset, 0px) + ${covered}px)`,
        zIndex: 2,
        bgcolor: "background.default",
        // Over the page's own margin, so that nothing shows beside or below it.
        mx: { xs: -2, md: 0 },
        px: { xs: 2, md: 0 },
        mt: "auto",
        // On a phone the frame keeps room for the navigation also while that is hidden by
        // the keyboard: then the input goes down into it.
        mb: {
          xs: `calc(var(--bottom-inset, 0px) - ${16 + BOTTOM_NAV_HEIGHT}px - env(safe-area-inset-bottom, 0px))`,
          md: -3,
        },
        pt: 1,
        pb: { xs: 1.5, md: 3 },
      }}
    >
      {children}
      {!closed && (
        <Box sx={{ display: "flex", alignItems: "flex-end", gap: 1 }}>
          <TextField
            fullWidth
            multiline
            maxRows={5}
            placeholder="Frag etwas …"
            value={draft}
            onChange={(event) => onDraft(event.target.value)}
            onKeyDown={handleKey}
            slotProps={{
              htmlInput: { "aria-label": "Frage", maxLength: MAX_CHARS, enterKeyHint: hasKeyboard() ? "send" : "enter" },
              input: { sx: { minHeight: 48, py: 1.25, px: 1.75, bgcolor: "background.paper" } },
            }}
          />
          {answering ? (
            <Button variant="outlined" color="inherit" startIcon={<StopIcon />} onClick={onStop} disabled={!canStop} sx={button}>
              Stopp
            </Button>
          ) : (
            <Button variant="contained" aria-label="Senden" onClick={onSend} disabled={!draft.trim()} sx={button}>
              <SendIcon />
            </Button>
          )}
        </Box>
      )}
    </Box>
  );
};

export default Composer;
