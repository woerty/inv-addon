import { useEffect, useState } from "react";
import {
  Autocomplete,
  Box,
  Button,
  Chip,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  MenuItem,
  TextField,
  Typography,
} from "@mui/material";
import MenuBookIcon from "@mui/icons-material/MenuBook";
import type { Dish, MealSlot, Person, PlanEntry, PlanEntryInput, PlanEntryUpdate } from "../../types";
import { SLOTS, SLOT_LABELS, addDays, dayMonth, weekdayLong } from "./plannerUtils";

/** Who eats: one chip per person, in the person's color when chosen. */
export const PersonChips = ({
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
  <Box sx={{ display: "flex", gap: 0.75, flexWrap: "wrap" }}>
    {persons.map((person) => {
      const on = selected.includes(person.id);
      return (
        <Chip
          key={person.id}
          label={person.name}
          variant={on ? "filled" : "outlined"}
          onClick={() =>
            onChange(on ? selected.filter((id) => id !== person.id) : [...selected, person.id])
          }
          sx={
            on
              ? {
                  bgcolor: colors[person.id],
                  color: "#111",
                  "&:hover": { bgcolor: colors[person.id], opacity: 0.85 },
                }
              : undefined
          }
        />
      );
    })}
    {persons.length === 0 && (
      <Typography variant="body2" color="text.secondary">
        Noch keine Personen angelegt (Menü → Personen).
      </Typography>
    )}
  </Box>
);

const cellLabel = (day: string, slot: MealSlot) =>
  `${weekdayLong(day)}, ${dayMonth(day)} · ${SLOT_LABELS[slot]}`;

/** Add something to one cell without dragging: a saved dish, or free text
 *  for what has no recipe (leftovers, eating out). */
export const AddEntryDialog = ({
  cell,
  dishes,
  persons,
  colors,
  defaultPersonIds,
  onClose,
  onCreate,
  onNewDish,
}: {
  /** null closes the dialog. */
  cell: { day: string; slot: MealSlot } | null;
  dishes: Dish[];
  persons: Person[];
  colors: Record<number, string>;
  defaultPersonIds: number[];
  onClose: () => void;
  onCreate: (input: PlanEntryInput) => void;
  /** Create a dish called `name` first, then plan it into the cell. */
  onNewDish: (name: string) => void;
}) => {
  const [dish, setDish] = useState<Dish | null>(null);
  const [text, setText] = useState("");
  const [personIds, setPersonIds] = useState<number[]>([]);

  useEffect(() => {
    if (cell === null) return;
    setDish(null);
    setText("");
    setPersonIds(defaultPersonIds);
    // Reset only when the dialog opens for a cell, not when the defaults change.
  }, [cell]);

  const title = text.trim();
  const canAdd = (dish !== null || title !== "") && (persons.length === 0 || personIds.length > 0);

  const add = () => {
    if (!cell || !canAdd) return;
    onCreate({
      day: cell.day,
      slot: cell.slot,
      dish_id: dish?.id ?? null,
      title: dish ? undefined : title,
      person_ids: personIds,
    });
  };

  return (
    <Dialog open={cell !== null} onClose={onClose} fullWidth maxWidth="xs">
      <DialogTitle>{cell ? cellLabel(cell.day, cell.slot) : ""}</DialogTitle>
      <DialogContent>
        <Autocomplete
          freeSolo
          autoHighlight
          options={dishes}
          getOptionLabel={(option) => (typeof option === "string" ? option : option.name)}
          value={dish}
          inputValue={text}
          onInputChange={(_, value) => setText(value)}
          onChange={(_, value) => setDish(typeof value === "string" ? null : value)}
          renderInput={(params) => (
            <TextField
              {...params}
              autoFocus
              label="Gericht oder freier Text"
              placeholder="z. B. Reste, auswärts essen"
              sx={{ mt: 1 }}
              onKeyDown={(e) => {
                if (e.key === "Enter" && dish === null && title !== "") add();
              }}
            />
          )}
        />
        <Typography variant="subtitle2" color="text.secondary" sx={{ mt: 2, mb: 1 }}>
          Wer isst mit?
        </Typography>
        <PersonChips persons={persons} colors={colors} selected={personIds} onChange={setPersonIds} />
      </DialogContent>
      <DialogActions>
        <Button
          sx={{ mr: "auto" }}
          disabled={dish !== null}
          onClick={() => onNewDish(title)}
        >
          Als neues Gericht anlegen
        </Button>
        <Button onClick={onClose}>Abbrechen</Button>
        <Button variant="contained" onClick={add} disabled={!canAdd}>
          Hinzufügen
        </Button>
      </DialogActions>
    </Dialog>
  );
};

/** One plan entry: who eats, how much is cooked, a note, when. */
export const EntryDialog = ({
  entry,
  persons,
  colors,
  onClose,
  onSave,
  onDelete,
  onDuplicate,
  onAccept,
  onOpenDish,
}: {
  /** null closes the dialog. */
  entry: PlanEntry | null;
  persons: Person[];
  colors: Record<number, string>;
  onClose: () => void;
  onSave: (entry: PlanEntry, update: PlanEntryUpdate) => void;
  onDelete: (entry: PlanEntry) => void;
  /** Copy to the same meal of the following day. */
  onDuplicate: (entry: PlanEntry, day: string) => void;
  onAccept: (entry: PlanEntry) => void;
  onOpenDish: (dishId: number) => void;
}) => {
  const [title, setTitle] = useState("");
  const [day, setDay] = useState("");
  const [slot, setSlot] = useState<MealSlot>("abend");
  const [personIds, setPersonIds] = useState<number[]>([]);
  const [servings, setServings] = useState("");
  const [note, setNote] = useState("");

  useEffect(() => {
    if (entry === null) return;
    setTitle(entry.title);
    setDay(entry.day);
    setSlot(entry.slot);
    setPersonIds(entry.person_ids);
    setServings(entry.servings != null ? String(entry.servings) : "");
    setNote(entry.note);
  }, [entry]);

  if (entry === null) return null;

  const portions = servings.trim() === "" ? null : Number(servings);
  const valid =
    title.trim() !== "" &&
    day !== "" &&
    (portions === null || (Number.isInteger(portions) && portions >= 1 && portions <= 50)) &&
    (persons.length === 0 || personIds.length > 0);

  const save = () => {
    const update: PlanEntryUpdate = { person_ids: personIds, servings: portions, note };
    if (entry.dish_id === null) update.title = title.trim();
    if (day !== entry.day || slot !== entry.slot) {
      update.day = day;
      update.slot = slot;
    }
    onSave(entry, update);
  };

  return (
    <Dialog open onClose={onClose} fullWidth maxWidth="xs">
      <DialogTitle sx={{ display: "flex", alignItems: "center", gap: 1 }}>
        <Box sx={{ flex: 1, overflowWrap: "anywhere" }}>{entry.title}</Box>
        {entry.proposed && <Chip size="small" color="secondary" label="Vorschlag" />}
      </DialogTitle>
      <DialogContent>
        {entry.dish_id !== null ? (
          <Button
            startIcon={<MenuBookIcon />}
            onClick={() => onOpenDish(entry.dish_id as number)}
            sx={{ mb: 1 }}
          >
            Rezept ansehen
          </Button>
        ) : (
          <TextField
            label="Titel"
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            fullWidth
            sx={{ mt: 1, mb: 1 }}
          />
        )}
        <Box sx={{ display: "flex", gap: 1.5, mt: 1 }}>
          <TextField
            label="Tag"
            type="date"
            value={day}
            onChange={(e) => setDay(e.target.value)}
            sx={{ flex: 1 }}
            slotProps={{ inputLabel: { shrink: true } }}
          />
          <TextField
            select
            label="Mahlzeit"
            value={slot}
            onChange={(e) => setSlot(e.target.value as MealSlot)}
            sx={{ flex: 1 }}
          >
            {SLOTS.map((s) => (
              <MenuItem key={s} value={s}>
                {SLOT_LABELS[s]}
              </MenuItem>
            ))}
          </TextField>
        </Box>
        <Typography variant="subtitle2" color="text.secondary" sx={{ mt: 2, mb: 1 }}>
          Wer isst mit?
        </Typography>
        <PersonChips persons={persons} colors={colors} selected={personIds} onChange={setPersonIds} />
        <TextField
          label="Portionen"
          type="number"
          value={servings}
          onChange={(e) => setServings(e.target.value)}
          placeholder={String(Math.max(1, personIds.length))}
          helperText="Leer = eine pro Person. Mehr eintragen, wenn für Reste mitgekocht wird."
          fullWidth
          sx={{ mt: 2 }}
          slotProps={{ inputLabel: { shrink: true }, htmlInput: { min: 1, max: 50 } }}
        />
        <TextField
          label="Notiz"
          value={note}
          onChange={(e) => setNote(e.target.value)}
          fullWidth
          multiline
          sx={{ mt: 2 }}
        />
      </DialogContent>
      <DialogActions sx={{ flexWrap: "wrap" }}>
        <Button color="error" onClick={() => onDelete(entry)}>
          Löschen
        </Button>
        <Button sx={{ mr: "auto" }} onClick={() => onDuplicate(entry, addDays(entry.day, 1))}>
          Auch am Folgetag
        </Button>
        {entry.proposed && (
          <Button color="success" onClick={() => onAccept(entry)}>
            Übernehmen
          </Button>
        )}
        <Button variant="contained" onClick={save} disabled={!valid}>
          Speichern
        </Button>
      </DialogActions>
    </Dialog>
  );
};
