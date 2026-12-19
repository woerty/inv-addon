import { useEffect, useRef, useState } from "react";
import {
  Box,
  Chip,
  CircularProgress,
  IconButton,
  TextField,
  Typography,
} from "@mui/material";
import AutoAwesomeIcon from "@mui/icons-material/AutoAwesome";
import CloseIcon from "@mui/icons-material/Close";
import SendIcon from "@mui/icons-material/Send";
import { askPlanner } from "../../api/client";
import { errorText } from "./plannerUtils";

export interface PlannerTurn {
  role: "user" | "assistant";
  content: string;
  /** What the app did with the answer: shown under it, never sent back. */
  outcome?: string;
  failed?: boolean;
}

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
  onClose,
  onPlanChanged,
}: {
  start: string;
  end: string;
  rangeLabel: string;
  /** Kept by the page, so closing the panel doesn't lose the conversation. */
  turns: PlannerTurn[];
  onTurns: (update: (turns: PlannerTurn[]) => PlannerTurn[]) => void;
  onClose: () => void;
  onPlanChanged: () => void;
}) => {
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const bottom = useRef<HTMLDivElement>(null);

  useEffect(() => {
    bottom.current?.scrollIntoView({ block: "end" });
  }, [turns, busy]);

  const send = async (message: string) => {
    const wish = message.trim();
    if (!wish || busy) return;
    // What went wrong earlier is not part of the conversation Claude sees.
    const history = turns.filter((t) => !t.failed).map(({ role, content }) => ({ role, content }));
    onTurns((t) => [...t, { role: "user", content: wish }]);
    setText("");
    setBusy(true);
    try {
      const answer = await askPlanner(start, end, wish, history);
      onTurns((t) => [
        ...t,
        {
          role: "assistant",
          content: answer.reply,
          outcome: outcomeText(answer.added, answer.removed, answer.new_dishes, answer.skipped),
        },
      ]);
      if (answer.added || answer.removed) onPlanChanged();
    } catch (e) {
      // Drop the wish from what is sent next time, too: it got no answer.
      onTurns((t) => [
        ...t.slice(0, -1),
        { role: "user", content: wish, failed: true },
        { role: "assistant", content: errorText(e), failed: true },
      ]);
    } finally {
      setBusy(false);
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
        <IconButton onClick={onClose} aria-label="Schließen">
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
                  sx={{ height: "auto", py: 0.5, "& .MuiChip-label": { whiteSpace: "normal" } }}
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
                bgcolor: turn.failed
                  ? "rgba(219, 68, 55, 0.18)"
                  : turn.role === "user"
                    ? "primary.dark"
                    : "#2a2a2a",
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
        <IconButton color="primary" onClick={() => send(text)} disabled={busy || !text.trim()} aria-label="Senden">
          <SendIcon />
        </IconButton>
      </Box>
    </Box>
  );
};

export default AssistantPanel;
