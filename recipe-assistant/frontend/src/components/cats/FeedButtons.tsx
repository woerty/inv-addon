import type { ReactNode } from "react";
import { Box, Button, ToggleButton, ToggleButtonGroup, Typography } from "@mui/material";
import type { useCats } from "../../hooks/useCats";
import type { CatFood } from "../../types";
import { formatFraction } from "../../utils/format";

type Props = {
  foods: CatFood[];
  /** The kind whose amounts are offered. */
  food: CatFood;
  onFood: (id: number) => void;
  onFeed: (amount: number) => void;
  /** A feeding is on its way. */
  locked: boolean;
  /** More beside the amounts, such as a field for another one. */
  children?: ReactNode;
};

/** What the cats get: the kind of food, then one button per usual amount. A
 *  tap on an amount enters it. */
const FeedButtons = ({ foods, food, onFood, onFeed, locked, children }: Props) => (
  <>
    <ToggleButtonGroup
      exclusive
      value={food.id}
      onChange={(_, id: number | null) => id !== null && onFood(id)}
      aria-label="Futtersorte"
      // Apart from each other, so that many kinds can go on a second line.
      sx={{
        display: "flex",
        flexWrap: "wrap",
        gap: 1,
        mb: 1.5,
        "& .MuiToggleButtonGroup-grouped": {
          m: 0,
          px: 1.5,
          minHeight: 44,
          border: 1,
          borderColor: "divider",
          borderRadius: 2,
        },
      }}
    >
      {foods.map(({ id, name }) => (
        <ToggleButton key={id} value={id}>
          {name}
        </ToggleButton>
      ))}
    </ToggleButtonGroup>
    <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap", alignItems: "center" }}>
      {food.amounts.map((amount) => (
        <Button
          key={amount}
          variant="contained"
          disabled={locked}
          onClick={() => onFeed(amount)}
          sx={{ minHeight: 48, minWidth: 72, fontSize: "1rem" }}
        >
          {[formatFraction(amount), food.unit].filter(Boolean).join(" ")}
        </Button>
      ))}
      {children}
    </Box>
  </>
);

type NoteProps = {
  cats: Pick<ReturnType<typeof useCats>, "phase" | "found" | "refresh">;
  /** Stands there when there is nothing to say. */
  idle?: ReactNode;
};

/** What there is to say about the last tap: that it is on its way, or what
 *  the log says when no answer came. That may be about somebody else's entry,
 *  and one that is missing may still arrive: so it asks to look, and never to
 *  tap again. It keeps its height, so the page does not move with it. */
export const FeedingNote = ({ cats: { phase, found, refresh }, idle = null }: NoteProps) => {
  const seen = found ? "Keine Antwort. Im Verlauf steht so eine Fütterung, bitte kurz prüfen" : null;
  const text = {
    idle: seen,
    sending: "Wird eingetragen …",
    entered: seen ?? "Eingetragen",
    looking: "Keine Antwort, es wird nachgesehen …",
    unclear: "Unklar, ob das eingetragen ist",
    missing: "Keine Antwort. Im Verlauf steht noch keine solche Fütterung",
  }[phase];
  return (
    <Box role="status" sx={{ display: "flex", alignItems: "center", gap: 1, minHeight: 48 }}>
      {text ? (
        <Typography variant="body2" sx={{ flex: 1, minWidth: 0 }}>
          {text}
        </Typography>
      ) : (
        idle
      )}
      {(phase === "unclear" || phase === "missing") && (
        <Button size="small" onClick={() => void refresh()} sx={{ minHeight: 44, flexShrink: 0 }}>
          Nachsehen
        </Button>
      )}
    </Box>
  );
};

export default FeedButtons;
