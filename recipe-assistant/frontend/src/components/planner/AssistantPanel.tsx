import { useEffect, useRef } from "react";
import {
  Box,
  Button,
  Chip,
  CircularProgress,
  IconButton,
  TextField,
  Typography,
} from "@mui/material";
import { alpha } from "@mui/material/styles";
import AutoAwesomeIcon from "@mui/icons-material/AutoAwesome";
import CloseIcon from "@mui/icons-material/Close";
import SendIcon from "@mui/icons-material/Send";
import { askPlanner } from "../../api/client";
import { createKeptState } from "../../hooks/keptState";
import { errorText } from "../../utils/format";

export interface PlannerTurn {
  role: "user" | "assistant";
  content: string;
  /** What the app did with the answer: shown under it, never sent back. */
  outcome?: string;
  failed?: boolean;
}

/** The wish being typed is still there when the panel or the page was left. */
const keptWish = createKeptState("");
const setText = (text: string) => keptWish.set(() => text);

const STARTERS = [
  "Plane die Abendessen für die ganze Woche.",
  "Verbrauche zuerst, was bald abläuft.",
  "Fülle die leeren Abende, möglichst mit dem, was da ist.",
  "Schlag drei schnelle Mittagessen vor.",
];

const outcomeText = (added: number, removed: number, newDishes: number, skipped: string[]) => {
  const parts = [];
  if (added) parts.push(`${added} ${added === 1 ? "Vorschlag" : "Vorschläge"} im Plan`);
  if (removed) parts.push(`${removed} ersetzt`);
  if (newDishes) parts.push(`${newDishes} ${newDishes === 1 ? "neues Gericht" : "neue Gerichte"}`);
  if (!parts.length) parts.push("Nichts am Plan geändert");
  return [parts.join(" · "), ...skipped.map((s) => `Nicht übernommen: ${s}`)].join("\n");
};

/** The planning conversation: a wish goes in, proposals land in the grid,
 *  the household reacts, the next wish refines. Fills its parent, which is a
 *  column next to the grid on wide screens and a dialog on narrow ones. */
const AssistantPanel = ({
  start,
  end,
  rangeLabel,
  turns,
  onTurns,
  onAnswered,
  onClose,
}: {
  start: string;
  end: string;
  rangeLabel: string;
  /** Kept outside: closing the panel or leaving the page loses nothing. */
  turns: PlannerTurn[];
  onTurns: (update: (turns: PlannerTurn[]) => PlannerTurn[]) => void;
  /** The plan may be another one now, also when the conversation was cleared. */
  onAnswered: () => void;
  onClose: () => void;
}) => {
  const text = keptWish.use();
  // A wish without its answer yet; also one sent before the page was left.
  const last = turns[turns.length - 1];
  const busy = last?.role === "user" && !last.failed;
  const bottom = useRef<HTMLDivElement>(null);

  useEffect(() => {
    bottom.current?.scrollIntoView({ block: "end" });
  }, [turns, busy]);

  const send = async (message: string) => {
    const wish = message.trim();
    if (!wish || busy) return;
    // What went wrong earlier is not part of the conversation Claude sees.
    const history = turns.filter((t) => !t.failed).map(({ role, content }) => ({ role, content }));
    const asked: PlannerTurn = { role: "user", content: wish };
    onTurns((t) => [...t, asked]);
    setText("");
    // The answer belongs to its wish; the conversation may have been cleared
    // (another week) while Claude was thinking.
    const answered = (...replies: PlannerTurn[]) =>
      onTurns((t) => (t[t.length - 1] === asked ? [...t.slice(0, -1), ...replies] : t));
    try {
      const answer = await askPlanner(start, end, wish, history);
      answered(asked, {
        role: "assistant",
        content: answer.reply,
        outcome: outcomeText(answer.added, answer.removed, answer.new_dishes, answer.skipped),
      });
    } catch (e) {
      // Drop the wish from what is sent next time, too: it got no answer.
      answered({ ...asked, failed: true }, { role: "assistant", content: errorText(e), failed: true });
    } finally {
      onAnswered();
    }
  };

  return (
    <Box sx={{ display: "flex", flexDirection: "column", height: "100%", minHeight: 0 }}>
      <Box sx={{ display: "flex", alignItems: "center", gap: 1, p: 1.5, pb: 1 }}>
        <AutoAwesomeIcon color="secondary" />
        <Box sx={{ flex: 1 }}>
          <Typography variant="subtitle1" sx={{ fontWeight: 700, lineHeight: 1.2 }}>
            Mit KI planen
          </Typography>
          <Typography variant="caption" color="text.secondary">
            {rangeLabel}
          </Typography>
        </Box>
        {turns.length > 0 && (
          <Button size="small" onClick={() => onTurns(() => [])} disabled={busy} sx={{ minHeight: 44 }}>
            Neu beginnen
          </Button>
        )}
        <IconButton onClick={onClose} aria-label="Schließen" sx={{ width: 44, height: 44 }}>
          <CloseIcon />
        </IconButton>
      </Box>

      <Box sx={{ flex: 1, overflowY: "auto", px: 1.5, minHeight: 0 }}>
        {turns.length === 0 && (
          <>
            <Typography variant="body2" color="text.secondary" sx={{ mb: 1.5 }}>
              Sag, was du für diese Woche möchtest. Claude kennt eure Vorlieben, den Vorrat, die
              gespeicherten Gerichte und was schon im Plan steht, und legt Vorschläge gestrichelt
              ins Raster. Verschieben, übernehmen oder verwerfen – und dann weiter verfeinern.
            </Typography>
            <Box sx={{ display: "flex", flexDirection: "column", gap: 0.75, alignItems: "flex-start" }}>
              {STARTERS.map((starter) => (
                <Chip
                  key={starter}
                  label={starter}
                  variant="outlined"
                  onClick={() => send(starter)}
                  disabled={busy}
                  sx={{ height: "auto", minHeight: 44, py: 0.5, "& .MuiChip-label": { whiteSpace: "normal" } }}
                />
              ))}
            </Box>
          </>
        )}
        {turns.map((turn, i) => (
          <Box
            key={i}
            sx={{ display: "flex", justifyContent: turn.role === "user" ? "flex-end" : "flex-start", mb: 1 }}
          >
            <Box
              sx={{
                maxWidth: "88%",
                px: 1.25,
                py: 0.75,
                borderRadius: 2,
                bgcolor: (theme) =>
                  turn.failed
                    ? alpha(theme.palette.error.main, 0.18)
                    : turn.role === "user"
                      ? theme.palette.primary.dark
                      : theme.palette.background.tile,
                opacity: turn.failed && turn.role === "user" ? 0.6 : 1,
              }}
            >
              <Typography variant="body2" sx={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>
                {turn.content}
              </Typography>
              {turn.outcome && (
                <Typography
                  variant="caption"
                  color="secondary.light"
                  component="div"
                  sx={{ mt: 0.5, whiteSpace: "pre-wrap" }}
                >
                  {turn.outcome}
                </Typography>
              )}
            </Box>
          </Box>
        ))}
        {busy && (
          <Box sx={{ display: "flex", alignItems: "center", gap: 1, mb: 1 }}>
            <CircularProgress size={16} />
            <Typography variant="body2" color="text.secondary">
              Claude plant … das kann eine Minute dauern.
            </Typography>
          </Box>
        )}
        <div ref={bottom} />
      </Box>

      <Box sx={{ display: "flex", gap: 1, p: 1.5, alignItems: "flex-end" }}>
        <TextField
          size="small"
          placeholder="Wunsch oder Änderung"
          value={text}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              send(text);
            }
          }}
          multiline
          maxRows={5}
          fullWidth
        />
        <IconButton
          color="primary"
          onClick={() => send(text)}
          disabled={busy || !text.trim()}
          aria-label="Senden"
          sx={{ width: 44, height: 44 }}
        >
          <SendIcon />
        </IconButton>
      </Box>
    </Box>
  );
};

export default AssistantPanel;
