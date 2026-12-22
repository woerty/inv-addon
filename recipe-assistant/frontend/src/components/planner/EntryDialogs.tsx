import { useEffect, useState, type HTMLAttributes, type ReactNode } from "react";
import {
  Autocomplete,
  Box,
  Button,
  Chip,
  MenuItem,
  TextField,
  Typography,
  useMediaQuery,
  type PopperProps,
} from "@mui/material";
import ContentCopyIcon from "@mui/icons-material/ContentCopy";
import MenuBookIcon from "@mui/icons-material/MenuBook";
import type { Dish, MealSlot, Person, PlanEntry, PlanEntryInput, PlanEntryUpdate } from "../../types";
import { formatDayMonth, formatWeekday } from "../../utils/format";
import { useConfirm } from "../common/ConfirmProvider";
import { useUnsavedChanges } from "../layout/LeaveGuard";
import CellDialog, { type Cell } from "./CellDialog";
import PersonChips from "./PersonChips";
import PlannerDialog from "./PlannerDialog";
import { SLOTS, SLOT_LABELS, addDays } from "./plannerUtils";

const cellLabel = (day: string, slot: MealSlot) =>
  `${formatWeekday(day)}, ${formatDayMonth(day)} · ${SLOT_LABELS[slot]}`;

/** Closes the dialog, once the person agreed to lose what is not saved. */
const useAskingClose = (changed: boolean, unsaved: string, onClose: () => void) => {
  const confirm = useConfirm();
  useUnsavedChanges(changed, unsaved);
  return async () => {
    const drop =
      !changed ||
      (await confirm({ title: "Änderungen verwerfen?", text: unsaved, confirmLabel: "Verwerfen", danger: true }));
    if (drop) onClose();
  };
};

/** The dishes stand in the dialog itself, under the field, instead of
 *  popping up over the buttons. */
const InlineList = ({ children }: PopperProps) => <Box sx={{ mt: 1 }}>{children as ReactNode}</Box>;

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
  cell: Cell | null;
  dishes: Dish[];
  persons: Person[];
  colors: Record<number, string>;
  defaultPersonIds: number[];
  onClose: () => void;
  /** The dialog waits for it; it stays open when that fails. */
  onCreate: (input: PlanEntryInput) => Promise<void>;
  /** Create a dish called `name` first, then plan it into the cell. */
  onNewDish: (name: string) => void;
}) => {
  // On a phone the keyboard would cover the dishes before anybody saw them.
  const touch = useMediaQuery("(pointer: coarse)", { noSsr: true });
  const [dish, setDish] = useState<Dish | null>(null);
  const [text, setText] = useState("");
  const [personIds, setPersonIds] = useState<number[]>([]);
  const [adding, setAdding] = useState(false);

  useEffect(() => {
    if (cell === null) return;
    setDish(null);
    setText("");
    setPersonIds(defaultPersonIds);
    // Reset only when the dialog opens for a cell, not when the defaults change.
  }, [cell]);

  const title = text.trim();
  const canAdd = !adding && (dish !== null || title !== "") && (persons.length === 0 || personIds.length > 0);
  const close = useAskingClose(cell !== null && title !== "", "Der Eintrag steht noch nicht im Plan.", onClose);

  const add = async () => {
    if (!cell || !canAdd) return;
    setAdding(true);
    await onCreate({
      day: cell.day,
      slot: cell.slot,
      dish_id: dish?.id ?? null,
      title: dish ? undefined : title,
      person_ids: personIds,
    });
    setAdding(false);
  };

  return (
    <PlannerDialog
      open={cell !== null}
      title={cell ? cellLabel(cell.day, cell.slot) : ""}
      onClose={close}
      actions={
        <>
          <Button sx={{ mr: "auto" }} disabled={dish !== null} onClick={() => onNewDish(title)}>
            Neues Gericht
          </Button>
          <Button variant="contained" onClick={add} disabled={!canAdd}>
            Hinzufügen
          </Button>
        </>
      }
    >
      <Typography variant="subtitle2" color="text.secondary" sx={{ mb: 0.5 }}>
        Wer isst mit?
      </Typography>
      <PersonChips persons={persons} colors={colors} selected={personIds} onChange={setPersonIds} />
      <Autocomplete
        open
        freeSolo
        autoHighlight
        options={dishes}
        getOptionLabel={(option) => (typeof option === "string" ? option : option.name)}
        getOptionKey={(option) => (typeof option === "string" ? option : option.id)}
        value={dish}
        inputValue={text}
        onInputChange={(_, value) => setText(value)}
        onChange={(_, value) => setDish(typeof value === "string" ? null : value)}
        slots={{ popper: InlineList }}
        slotProps={{
          // Empty when no dish is called like that: free text.
          paper: { variant: "outlined", sx: { "&:empty": { display: "none" } } } as HTMLAttributes<HTMLDivElement>,
          listbox: { sx: { maxHeight: { xs: "none", sm: "40vh" }, "& .MuiAutocomplete-option": { minHeight: 44 } } },
        }}
        renderInput={(params) => (
          <TextField
            {...params}
            autoFocus={!touch}
            label="Gericht oder freier Text"
            placeholder="z. B. Reste, auswärts essen"
            sx={{ mt: 2 }}
            onKeyDown={(e) => {
              if (e.key === "Enter" && dish === null && title !== "") add();
            }}
          />
        )}
      />
    </PlannerDialog>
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
  onCopy,
  onAccept,
  onOpenDish,
}: {
  /** null closes the dialog. */
  entry: PlanEntry | null;
  persons: Person[];
  colors: Record<number, string>;
  onClose: () => void;
  /** The dialog waits for it; it stays open when that fails. */
  onSave: (entry: PlanEntry, update: PlanEntryUpdate) => Promise<unknown>;
  onDelete: (entry: PlanEntry) => void;
  /** Copy to another day or meal; answers whether that went well. */
  onCopy: (entry: PlanEntry, cell: Cell) => Promise<boolean>;
  onAccept: (entry: PlanEntry) => void;
  onOpenDish: (dishId: number) => void;
}) => {
  const [title, setTitle] = useState("");
  const [day, setDay] = useState("");
  const [slot, setSlot] = useState<MealSlot>("abend");
  const [personIds, setPersonIds] = useState<number[]>([]);
  const [servings, setServings] = useState("");
  const [note, setNote] = useState("");
  const [choosing, setChoosing] = useState(false); // where to copy to
  const [copying, setCopying] = useState(false);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setChoosing(false);
    setCopying(false);
    if (entry === null) return;
    setTitle(entry.title);
    setDay(entry.day);
    setSlot(entry.slot);
    setPersonIds(entry.person_ids);
    setServings(entry.servings != null ? String(entry.servings) : "");
    setNote(entry.note);
  }, [entry]);

  const portions = servings.trim() === "" ? null : Number(servings);
  const valid =
    title.trim() !== "" &&
    day !== "" &&
    (portions === null || (Number.isInteger(portions) && portions >= 1 && portions <= 50)) &&
    (persons.length === 0 || personIds.length > 0);
  // The copy is made of what is saved.
  const changed =
    entry !== null &&
    (title !== entry.title ||
      day !== entry.day ||
      slot !== entry.slot ||
      portions !== entry.servings ||
      note !== entry.note ||
      [...personIds].sort().join() !== [...entry.person_ids].sort().join());
  const close = useAskingClose(changed, "Die Änderung am Eintrag ist noch nicht gespeichert.", onClose);

  if (entry === null) return null;

  const save = async () => {
    const update: PlanEntryUpdate = { person_ids: personIds, servings: portions, note };
    if (entry.dish_id === null) update.title = title.trim();
    if (day !== entry.day || slot !== entry.slot) {
      update.day = day;
      update.slot = slot;
    }
    setSaving(true);
    await onSave(entry, update);
    setSaving(false);
  };

  const nextDay = { day: addDays(entry.day, 1), slot: entry.slot };
  const copyToNextDay = async () => {
    setCopying(true);
    if (await onCopy(entry, nextDay)) onClose();
    else setCopying(false);
  };

  return (
    <>
      <PlannerDialog
        open
        title={entry.title}
        subtitle={cellLabel(entry.day, entry.slot)}
        badge={entry.proposed && <Chip size="small" color="secondary" label="Vorschlag" />}
        onClose={close}
        actions={
          <>
            <Button color="error" sx={{ mr: "auto" }} onClick={() => onDelete(entry)}>
              Löschen
            </Button>
            {entry.proposed && (
              <Button color="success" onClick={() => onAccept(entry)}>
                Übernehmen
              </Button>
            )}
            <Button variant="contained" onClick={save} disabled={!valid || saving}>
              Speichern
            </Button>
          </>
        }
      >
        {entry.dish_id !== null ? (
          <Button
            variant="outlined"
            fullWidth
            startIcon={<MenuBookIcon />}
            onClick={() => onOpenDish(entry.dish_id as number)}
            sx={{ minHeight: 44 }}
          >
            Rezept ansehen
          </Button>
        ) : (
          <TextField label="Titel" value={title} onChange={(e) => setTitle(e.target.value)} fullWidth sx={{ mt: 1 }} />
        )}
        <Typography variant="subtitle2" color="text.secondary" sx={{ mt: 2, mb: 0.5 }}>
          Wer isst mit?
        </Typography>
        <PersonChips persons={persons} colors={colors} selected={personIds} onChange={setPersonIds} />
        <Box sx={{ display: "flex", gap: 1.5, mt: 2 }}>
          <TextField
            label="Tag"
            type="date"
            value={day}
            onChange={(e) => setDay(e.target.value)}
            sx={{ flex: 1, minWidth: 0 }}
            slotProps={{ inputLabel: { shrink: true } }}
          />
          <TextField
            select
            label="Mahlzeit"
            value={slot}
            onChange={(e) => setSlot(e.target.value as MealSlot)}
            sx={{ flex: 1, minWidth: 0 }}
          >
            {SLOTS.map((s) => (
              <MenuItem key={s} value={s}>
                {SLOT_LABELS[s]}
              </MenuItem>
            ))}
          </TextField>
        </Box>
        <TextField
          label="Portionen"
          type="number"
          value={servings}
          onChange={(e) => setServings(e.target.value)}
          placeholder={String(Math.max(1, personIds.length))}
          helperText="Leer = eine pro Person. Mehr eintragen, wenn für Reste mitgekocht wird."
          fullWidth
          sx={{ mt: 2 }}
          slotProps={{ inputLabel: { shrink: true }, htmlInput: { min: 1, max: 50, inputMode: "numeric" } }}
        />
        <TextField
          label="Notiz"
          value={note}
          onChange={(e) => setNote(e.target.value)}
          fullWidth
          multiline
          sx={{ mt: 2 }}
        />
        <Typography variant="subtitle2" color="text.secondary" sx={{ mt: 2.5, mb: 1 }}>
          Kopieren
        </Typography>
        <Box sx={{ display: "flex", gap: 1, "& .MuiButton-root": { flex: 1, minHeight: 44, px: 1 } }}>
          <Button variant="outlined" disabled={changed || copying} onClick={copyToNextDay}>
            Auch am Folgetag
          </Button>
          <Button
            variant="outlined"
            startIcon={<ContentCopyIcon />}
            disabled={changed || copying}
            onClick={() => setChoosing(true)}
          >
            Kopieren nach …
          </Button>
        </Box>
        {/* Always there, so that nothing moves when it is needed. */}
        <Typography variant="caption" color="text.secondary" component="div" sx={{ mt: 0.5, minHeight: "1.66em" }}>
          {changed && "Erst speichern, dann kopieren."}
        </Typography>
      </PlannerDialog>
      <CellDialog
        open={choosing}
        title="Kopieren nach"
        subtitle={entry.title}
        initial={nextDay}
        confirmLabel="Kopieren"
        onClose={() => setChoosing(false)}
        onPick={async (cell) => {
          const done = await onCopy(entry, cell);
          if (done) onClose();
          return done;
        }}
      />
    </>
  );
};
