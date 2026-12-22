import { Box, Chip, Typography } from "@mui/material";
import type { Person } from "../../types";

/** Drawn 32 px high, 44 px to tap. */
export const CHIP_TAP = {
  position: "relative",
  "&::after": { content: '""', position: "absolute", top: -7, bottom: -7, left: 0, right: 0 },
} as const;

/** Who eats: one chip per person, in the person's color when chosen. */
const PersonChips = ({
  persons,
  colors,
  selected,
  onChange,
}: {
  persons: Person[];
  colors: Record<number, string>;
  selected: number[];
  onChange: (ids: number[]) => void;
}) => (
  <Box sx={{ display: "flex", columnGap: 1, rowGap: 1.5, flexWrap: "wrap", py: 0.5 }}>
    {persons.map((person) => {
      const on = selected.includes(person.id);
      return (
        <Chip
          key={person.id}
          label={person.name}
          aria-pressed={on}
          variant={on ? "filled" : "outlined"}
          onClick={() => onChange(on ? selected.filter((id) => id !== person.id) : [...selected, person.id])}
          sx={{
            ...CHIP_TAP,
            minWidth: 56,
            ...(on && {
              bgcolor: colors[person.id],
              color: "background.default",
              "&:hover": { bgcolor: colors[person.id], opacity: 0.85 },
              "&.Mui-focusVisible": { bgcolor: colors[person.id] },
            }),
          }}
        />
      );
    })}
    {persons.length === 0 && (
      <Typography variant="body2" color="text.secondary">
        Noch keine Personen angelegt (Mehr → Personen).
      </Typography>
    )}
  </Box>
);

export default PersonChips;
