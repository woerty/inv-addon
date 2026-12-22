import { useState, type ReactNode } from "react";
import { Box, Button, Skeleton, Typography } from "@mui/material";
import ChevronRightIcon from "@mui/icons-material/ChevronRight";
import { Link } from "react-router-dom";
import SectionCard from "../common/SectionCard";

/** Above the link that covers a whole card. */
const ON_TOP = { position: "relative", zIndex: 1 } as const;

const RetryButton = ({ onRetry }: { onRetry: () => Promise<unknown> }) => {
  const [trying, setTrying] = useState(false);
  const retry = async () => {
    setTrying(true);
    await onRetry();
    setTrying(false);
  };
  return (
    <Button size="small" onClick={retry} disabled={trying} sx={{ ...ON_TOP, minHeight: 44, flexShrink: 0 }}>
      {trying ? "Einen Moment …" : "Erneut versuchen"}
    </Button>
  );
};

type NotLoadedProps = {
  /** What is missing, where the card's title does not say it. */
  what?: string;
  onRetry: () => Promise<unknown>;
  height?: number;
};

/** One line in the place of what could not be read. */
export const NotLoaded = ({ what, onRetry, height = 44 }: NotLoadedProps) => (
  <Box role="status" sx={{ display: "flex", alignItems: "center", gap: 1, minHeight: height }}>
    <Typography sx={{ flex: 1, minWidth: 0 }} variant="body2" color="warning.main">
      {what ? `${what} nicht geladen` : "Ließ sich nicht laden"}
    </Typography>
    <RetryButton onRetry={onRetry} />
  </Box>
);

/** A card whose first answer is on its way: its title, and where its content
 *  will be. Nothing to tap yet, as it may still move. */
export const WaitingCard = ({ title, icon }: { title: string; icon: ReactNode }) => (
  <Box
    role="status"
    aria-label={`${title} wird geladen`}
    // Most answers are faster than this delay: then nothing flickers.
    sx={{ "@keyframes appear": { from: { opacity: 0 } }, animation: "appear 200ms 300ms backwards" }}
  >
    <SectionCard>
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 1,
          minHeight: 44,
          mt: -1,
          mb: 0.5,
          color: "text.secondary",
          "& .MuiSvgIcon-root": { fontSize: 20 },
        }}
      >
        {icon}
        <Typography variant="subtitle2" noWrap>
          {title}
        </Typography>
      </Box>
      <Skeleton width="60%" />
      <Skeleton width="35%" />
      <Skeleton width="70%" />
    </SectionCard>
  </Box>
);

/** A line of a list: what it is, and at the right how it stands. */
export const Line = ({ name, value, dot }: { name: string; value: string; dot?: "error" | "warning" }) => (
  <Box sx={{ display: "flex", alignItems: "center", gap: 1, minHeight: 34 }}>
    {dot && <Box sx={{ width: 8, height: 8, borderRadius: "50%", bgcolor: `${dot}.main`, flexShrink: 0 }} />}
    <Typography noWrap sx={{ flex: 1, minWidth: 0 }}>
      {name}
    </Typography>
    <Typography variant="body2" color="text.secondary" sx={{ flexShrink: 0 }}>
      {value}
    </Typography>
  </Box>
);

type Props = {
  title: string;
  icon: ReactNode;
  /** The area the card is about. */
  to: string;
  /** Only the title leads there, because the card has buttons or links itself. */
  titleOnly?: boolean;
  /** The newest read failed; what is shown is the state before. */
  outdated?: boolean;
  onRetry?: () => Promise<unknown>;
  children: ReactNode;
};

/** A card of the start page. Its title leads into its area, and so does a tap
 *  anywhere on it. The title's row keeps its height whatever it says, so the
 *  page does not move when a read fails. */
const TodayCard = ({ title, icon, to, titleOnly = false, outdated = false, onRetry, children }: Props) => (
  <Box
    component="section"
    aria-label={title}
    // The frame fills whatever height the card has been given.
    sx={{ position: "relative", display: "grid", gridTemplateColumns: "minmax(0, 1fr)" }}
  >
    <SectionCard>
      <Box sx={{ display: "flex", alignItems: "center", gap: 1, mt: -1, mb: 0.5 }}>
        <Box
          component={Link}
          to={to}
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1,
            flex: 1,
            minWidth: 0,
            minHeight: 44,
            color: "text.secondary",
            textDecoration: "none",
            "& .MuiSvgIcon-root": { fontSize: 20 },
            "&:hover": { color: "text.primary" },
            ...(!titleOnly && { "&::after": { content: '""', position: "absolute", inset: 0, borderRadius: 2 } }),
            "&:focus-visible": { outline: "none" },
            [titleOnly ? "&:focus-visible" : "&:focus-visible::after"]: {
              outline: "2px solid",
              outlineColor: "primary.main",
            },
          }}
        >
          {icon}
          <Box sx={{ minWidth: 0 }}>
            <Typography variant="subtitle2" component="h3" noWrap sx={{ lineHeight: 1.4 }}>
              {title}
            </Typography>
            {outdated && (
              <Typography variant="caption" color="warning.main" component="div" noWrap sx={{ lineHeight: 1.3 }}>
                nicht aktualisiert
              </Typography>
            )}
          </Box>
          {!outdated && <ChevronRightIcon sx={{ ml: "auto" }} />}
        </Box>
        {outdated && onRetry && <RetryButton onRetry={onRetry} />}
      </Box>
      {children}
    </SectionCard>
  </Box>
);

export default TodayCard;
