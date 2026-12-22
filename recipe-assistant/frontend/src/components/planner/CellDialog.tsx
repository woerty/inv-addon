import { useEffect, useState } from "react";
import { Box, Button, TextField, ToggleButton, ToggleButtonGroup, Typography } from "@mui/material";
import type { MealSlot, Person } from "../../types";
import { formatNearDay } from "../../utils/format";
import PersonChips from "./PersonChips";
import PlannerDialog from "./PlannerDialog";
import { SLOTS, SLOT_LABELS, addDays, readDay, today } from "./plannerUtils";

export type Cell = { day: string; slot: MealSlot };

const Heading = ({ children }: { children: string }) => (
  <Typography variant="subtitle2" color="text.secondary" sx={{ mt: 2.5, mb: 1, "&:first-of-type": { mt: 0 } }}>
    {children}
  </Typography>
);

/** Choose a day and a meal: where a dish is planned or an entry copied to,
 *  without dragging it there. */
const CellDialog = ({
  open,
  title,
  subtitle,
  initial,
  confirmLabel,
  persons,
  colors = {},
  onClose,
  onPick,
}: {
  open: boolean;
  title: string;
  subtitle?: string;
  /** Chosen when the dialog opens. */
  initial: Cell;
  confirmLabel: string;
  /** Asks who eats, too; leave it out where that is settled. */
  persons?: Person[];
  colors?: Record<number, string>;
  onClose: () => void;
  /** The dialog waits for it, and stays open when it answers false. */
  onPick: (cell: Cell, personIds: number[]) => Promise<boolean>;
}) => {
  const [day, setDay] = useState(initial.day);
  const [slot, setSlot] = useState<MealSlot>(initial.slot);
  /** null = everybody. */
  const [chosen, setChosen] = useState<number[] | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!open) return;
    setDay(initial.day);
    setSlot(initial.slot);
    setChosen(null);
    // Reset only when the dialog opens.
  }, [open]);

  const personIds = chosen ?? (persons ?? []).map((p) => p.id);
  const valid = readDay(day) !== null && (!persons?.length || personIds.length > 0);
  const pick = async () => {
    setBusy(true);
    const done = await onPick({ day, slot }, personIds);
    setBusy(false);
    if (done) onClose();
  };

  return (
    <PlannerDialog
      open={open}
      title={title}
      subtitle={subtitle}
      onClose={onClose}
      actions={
        <Button variant="contained" onClick={pick} disabled={!valid || busy}>
          {confirmLabel}
        </Button>
      }
    >
      <Heading>Tag</Heading>
      <Box sx={{ display: "grid", gridTemplateColumns: "repeat(4, minmax(0, 1fr))", gap: 1 }}>
        {Array.from({ length: 8 }, (_, i) => addDays(today(), i)).map((near) => (
          <Button
            key={near}
            variant={near === day ? "contained" : "outlined"}
            color={near === day ? "primary" : "inherit"}
            aria-pressed={near === day}
            onClick={() => setDay(near)}
            sx={{ minWidth: 0, minHeight: 44, px: 0.5, fontSize: "0.8125rem", ...(near !== day && { borderColor: "divider" }) }}
          >
            {formatNearDay(near)}
          </Button>
        ))}
      </Box>
      <TextField
        label="Anderer Tag"
        type="date"
        value={day}
        onChange={(e) => setDay(e.target.value)}
        fullWidth
        sx={{ mt: 2 }}
        slotProps={{ inputLabel: { shrink: true } }}
      />
      <Heading>Mahlzeit</Heading>
      <ToggleButtonGroup
        exclusive
        fullWidth
        color="primary"
        value={slot}
        onChange={(_, next: MealSlot | null) => next && setSlot(next)}
        aria-label="Mahlzeit"
      >
        {SLOTS.map((s) => (
          <ToggleButton key={s} value={s} sx={{ minHeight: 44 }}>
            {SLOT_LABELS[s]}
          </ToggleButton>
        ))}
      </ToggleButtonGroup>
      {persons && (
        <>
          <Heading>Wer isst mit?</Heading>
          <PersonChips persons={persons} colors={colors} selected={personIds} onChange={setChosen} />
        </>
      )}
    </PlannerDialog>
  );
};

export default CellDialog;
