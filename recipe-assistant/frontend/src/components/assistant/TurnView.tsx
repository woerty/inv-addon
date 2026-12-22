import { useState } from "react";
import { Box, Button, ButtonBase, CircularProgress, Typography } from "@mui/material";
import { alpha } from "@mui/material/styles";
import ExpandMoreIcon from "@mui/icons-material/ExpandMore";
import ReplayIcon from "@mui/icons-material/Replay";
import type { Decision, Turn } from "../../hooks/useAssistantThread";
import type { ProposalCard as Card } from "../../types";
import ProposalCard from "./ProposalCard";
import SafeMarkdown from "./SafeMarkdown";

/** Room for two lines: while an answer is written, the page must not get shorter. */
const FOOT_HEIGHT = 44;

const dollars = new Intl.NumberFormat("de-DE", { minimumFractionDigits: 2, maximumFractionDigits: 2 });

/** "≈ 0,04 $"; "" when nothing was spent. */
const costText = (micros: number): string => {
  if (micros <= 0) return "";
  return micros < 5_000 ? "< 0,01 $" : `≈ ${dollars.format(micros / 1e6)} $`;
};

export const Question = ({ text, author }: { text: string; author?: string }) => (
  <Box sx={{ display: "flex", flexDirection: "column", alignItems: "flex-end", mb: 1.5 }}>
    {author && (
      <Typography variant="caption" color="text.secondary" sx={{ px: 0.5 }}>
        {author}
      </Typography>
    )}
    <Box
      sx={{
        maxWidth: "88%",
        px: 1.75,
        py: 1,
        borderRadius: 2,
        bgcolor: (theme) => alpha(theme.palette.primary.main, 0.18),
        whiteSpace: "pre-wrap",
        overflowWrap: "anywhere",
      }}
    >
      {text}
    </Box>
  </Box>
);

/** What Claude is doing right now. */
export const Activity = ({ text }: { text: string }) => (
  <Box role="status" sx={{ display: "flex", alignItems: "center", gap: 1.25, minHeight: FOOT_HEIGHT, mt: 1, color: "text.secondary" }}>
    <CircularProgress size={16} color="inherit" aria-hidden sx={{ flexShrink: 0 }} />
    <Typography
      variant="body2"
      sx={{ display: "-webkit-box", WebkitLineClamp: 2, WebkitBoxOrient: "vertical", overflow: "hidden", overflowWrap: "anywhere" }}
    >
      {text}
    </Typography>
  </Box>
);

/** Small print of an answer: where it looked, and what it cost. */
const Foot = ({ turn }: { turn: Turn }) => {
  const [open, setOpen] = useState(false);
  const text = [turn.labels.length > 0 && `hat nachgesehen: ${turn.labels.join(", ")}`, costText(turn.cost)]
    .filter(Boolean)
    .join(" · ");
  const line = (
    <Typography variant="caption" color="text.secondary">
      {text}
    </Typography>
  );
  if (turn.notes.length === 0) {
    return <Box sx={{ display: "flex", alignItems: "center", minHeight: FOOT_HEIGHT, mt: 1 }}>{line}</Box>;
  }
  return (
    <>
      <ButtonBase
        aria-expanded={open}
        aria-label={`Zwischenschritte. ${text}`}
        onClick={() => setOpen(!open)}
        sx={{ minHeight: FOOT_HEIGHT, mt: 1, gap: 0.5, textAlign: "left", borderRadius: 1 }}
      >
        {line}
        <ExpandMoreIcon
          fontSize="small"
          sx={{ color: "text.secondary", ...(open && { transform: "rotate(180deg)" }) }}
        />
      </ButtonBase>
      {open &&
        turn.notes.map((note, index) => (
          <Typography key={index} variant="body2" color="text.secondary" sx={{ mb: 1, overflowWrap: "anywhere" }}>
            {note}
          </Typography>
        ))}
    </>
  );
};

type Props = {
  turn: Turn;
  /** The answer is on its way: its text so far, and what goes on. */
  live?: { text: string; activity: string };
  /** An answer is on its way, this one or a later one. */
  locked: boolean;
  decisions: Record<number, Decision>;
  onApply: (card: Card) => void;
  onDismiss: (card: Card) => void;
  /** Offered below the last question when it got no full answer. */
  onRetry?: () => void;
};

/** A question and its answer. The order is the same while the answer comes and
 *  afterwards, so nothing moves when it is finished. */
const TurnView = ({ turn, live, locked, decisions, onApply, onDismiss, onRetry }: Props) => {
  const text = live?.text ?? turn.text;
  const cut = turn.status === "stopped" ? "Gestoppt." : turn.error;
  return (
    <Box component="article" sx={{ mb: 3 }}>
      <Question text={turn.question} author={turn.author} />
      {text && <SafeMarkdown text={text} />}
      {turn.cards.map((card) => (
        <ProposalCard
          key={card.id}
          card={card}
          decision={decisions[card.id]}
          locked={locked}
          onApply={onApply}
          onDismiss={onDismiss}
        />
      ))}
      {live ? (
        <Activity text={live.activity} />
      ) : (
        <>
          {cut && (
            <Box sx={{ display: "flex", flexWrap: "wrap", alignItems: "center", columnGap: 1.5, mt: 1, minHeight: 44 }}>
              <Typography color={turn.status === "stopped" ? "text.secondary" : "error.light"}>{cut}</Typography>
              {onRetry && (
                <Button startIcon={<ReplayIcon />} onClick={onRetry} sx={{ minHeight: 44 }}>
                  Nochmal
                </Button>
              )}
            </Box>
          )}
          <Foot turn={turn} />
        </>
      )}
    </Box>
  );
};

export default TurnView;
