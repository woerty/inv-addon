import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Dialog,
  DialogContent,
  IconButton,
  Paper,
  Typography,
  useMediaQuery,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";
import AutoAwesomeIcon from "@mui/icons-material/AutoAwesome";
import ChevronLeftIcon from "@mui/icons-material/ChevronLeft";
import ChevronRightIcon from "@mui/icons-material/ChevronRight";
import CloseIcon from "@mui/icons-material/Close";
import MenuBookIcon from "@mui/icons-material/MenuBook";
import ShoppingCartIcon from "@mui/icons-material/ShoppingCart";
import {
  DndContext,
  DragOverlay,
  MouseSensor,
  TouchSensor,
  pointerWithin,
  useSensor,
  useSensors,
  type DragEndEvent,
  type DragStartEvent,
} from "@dnd-kit/core";
import {
  acceptProposals,
  copyPlanEntry,
  createPlanEntry,
  deletePlanEntry,
  discardProposals,
  getDishes,
  getPersons,
  getPlan,
  updatePlanEntry,
} from "../api/client";
import { useNotification } from "../components/NotificationProvider";
import { useRegisterRefresh } from "../components/RefreshProvider";
import AssistantPanel, { type PlannerTurn } from "../components/planner/AssistantPanel";
import DishDialog, { type DishDialogTarget } from "../components/planner/DishDialog";
import DishLibrary from "../components/planner/DishLibrary";
import { AddEntryDialog, EntryDialog } from "../components/planner/EntryDialogs";
import NeedsDialog from "../components/planner/NeedsDialog";
import WeekGrid, { EntryCard, PersonDot, type DragData } from "../components/planner/WeekGrid";
import {
  addDays,
  errorText,
  mondayOf,
  personColors,
  rangeLabel,
  today,
  weekDays,
  weekNumber,
} from "../components/planner/plannerUtils";
import type { Dish, MealSlot, Person, PlanEntry, PlanEntryInput, PlanEntryUpdate } from "../types";

type Cell = { day: string; slot: MealSlot };

const PlannerPage = () => {
  const { notify } = useNotification();
  const theme = useTheme();
  // Wide enough for the grid and a column beside it.
  const roomy = useMediaQuery(theme.breakpoints.up("lg"), { noSsr: true });

  const [monday, setMonday] = useState(() => mondayOf(today()));
  const days = useMemo(() => weekDays(monday), [monday]);
  const start = monday;
  const end = addDays(monday, 6);

  const [persons, setPersons] = useState<Person[]>([]);
  const [dishes, setDishes] = useState<Dish[]>([]);
  const [entries, setEntries] = useState<PlanEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  /** null = the household's plan; a person id = that person's week. */
  const [personFilter, setPersonFilter] = useState<number | null>(null);
  /** What was asked for beside the grid; on narrow screens it opens over it. */
  const [wanted, setWanted] = useState<"dishes" | "assistant" | null>(null);
  // With room to spare the dishes are always there to drag from; on a phone
  // nothing covers the plan until asked.
  const side = wanted ?? (roomy ? "dishes" : null);
  const [dragging, setDragging] = useState<DragData | null>(null);
  const [copying, setCopying] = useState(false);

  const [openEntry, setOpenEntry] = useState<PlanEntry | null>(null);
  const [addCell, setAddCell] = useState<Cell | null>(null);
  const [dishTarget, setDishTarget] = useState<DishDialogTarget | null>(null);
  /** A dish being created from a cell's "+": planned there once it is saved. */
  const [planAfterSave, setPlanAfterSave] = useState<(Cell & { personIds: number[] }) | null>(null);
  const [needsOpen, setNeedsOpen] = useState(false);
  const [turns, setTurns] = useState<PlannerTurn[]>([]);

  const colors = useMemo(() => personColors(persons), [persons]);
  const defaultPersonIds = useMemo(
    () => (personFilter !== null ? [personFilter] : persons.map((p) => p.id)),
    [personFilter, persons]
  );

  // --- Loading ---

  const latest = useRef(0);
  const loadPlan = useCallback(async () => {
    const ticket = ++latest.current;
    try {
      const plan = await getPlan(start, end);
      if (ticket === latest.current) {
        setEntries(plan);
        setError("");
      }
    } catch (e) {
      if (ticket === latest.current) setError(errorText(e));
    } finally {
      if (ticket === latest.current) setLoading(false);
    }
  }, [start, end]);

  const loadDishes = useCallback(async () => {
    try {
      setDishes(await getDishes());
    } catch (e) {
      setError(errorText(e));
    }
  }, []);

  const loadAll = useCallback(async () => {
    getPersons().then(setPersons).catch(() => {});
    await Promise.all([loadPlan(), loadDishes()]);
  }, [loadPlan, loadDishes]);

  useEffect(() => {
    loadAll();
  }, [loadAll]);
  useRegisterRefresh(loadAll);

  /** Run a change; on failure say why and reload, since the screen may be ahead. */
  const attempt = async (change: () => Promise<void>) => {
    try {
      await change();
    } catch (e) {
      notify(errorText(e), "error");
      await loadPlan();
    }
  };

  const inWeek = (day: string) => day >= start && day <= end;
  const upsert = (entry: PlanEntry) =>
    setEntries((prev) => {
      const rest = prev.filter((e) => e.id !== entry.id);
      return inWeek(entry.day) ? [...rest, entry] : rest;
    });

  // --- Changes to the plan ---

  const createEntry = (input: PlanEntryInput) =>
    attempt(async () => {
      upsert(await createPlanEntry(input));
    });

  const moveEntry = (entry: PlanEntry, cell: Cell) =>
    attempt(async () => {
      // Show it in place right away; the answer brings the final position.
      setEntries((prev) =>
        prev.map((e) => (e.id === entry.id ? { ...e, ...cell, position: Number.MAX_SAFE_INTEGER } : e))
      );
      upsert(await updatePlanEntry(entry.id, cell));
    });

  const copyEntry = (entry: PlanEntry, cell: Cell) =>
    attempt(async () => {
      upsert(await copyPlanEntry(entry.id, cell.day, cell.slot));
    });

  const saveEntry = (entry: PlanEntry, update: PlanEntryUpdate) =>
    attempt(async () => {
      setOpenEntry(null);
      upsert(await updatePlanEntry(entry.id, update));
    });

  const removeEntry = (entry: PlanEntry) =>
    attempt(async () => {
      setOpenEntry(null);
      setEntries((prev) => prev.filter((e) => e.id !== entry.id));
      await deletePlanEntry(entry.id);
    });

  const accept = (ids?: number[]) =>
    attempt(async () => {
      setOpenEntry(null);
      await acceptProposals(start, end, ids);
      // Accepting turns the assistant's draft dishes into saved ones.
      await Promise.all([loadPlan(), loadDishes()]);
    });

  const discard = (ids?: number[]) =>
    attempt(async () => {
      await discardProposals(start, end, ids);
      await loadPlan();
    });

  // --- Drag & drop ---

  const sensors = useSensors(
    // A few pixels of travel before a press becomes a drag, so clicks still open.
    useSensor(MouseSensor, { activationConstraint: { distance: 6 } }),
    // On touch a long press drags; a swipe keeps scrolling the page.
    useSensor(TouchSensor, { activationConstraint: { delay: 220, tolerance: 8 } })
  );

  const onDragStart = (event: DragStartEvent) => {
    setDragging((event.active.data.current as DragData | undefined) ?? null);
    const press = event.activatorEvent as MouseEvent;
    setCopying(Boolean(press.ctrlKey || press.altKey || press.metaKey));
  };

  const onDragEnd = (event: DragEndEvent) => {
    const data = event.active.data.current as DragData | undefined;
    const cell = event.over?.data.current as Cell | undefined;
    setDragging(null);
    if (!data || !cell) return;
    if (data.kind === "dish") {
      createEntry({ ...cell, dish_id: data.dishId, person_ids: defaultPersonIds });
    } else if (copying) {
      copyEntry(data.entry, cell);
    } else if (data.entry.day !== cell.day || data.entry.slot !== cell.slot) {
      moveEntry(data.entry, cell);
    }
  };

  // --- What is shown ---

  const visible = useMemo(() => {
    const mine =
      personFilter === null ? entries : entries.filter((e) => e.person_ids.includes(personFilter));
    return [...mine].sort((a, b) => a.position - b.position || a.id - b.id);
  }, [entries, personFilter]);
  const proposals = entries.filter((e) => e.proposed);
  const isThisWeek = monday === mondayOf(today());
  const weekLabel = `KW ${weekNumber(monday)} · ${rangeLabel(start, end)}`;

  const changeWeek = (days: number) => {
    setMonday((m) => addDays(m, days));
    setTurns([]); // the conversation was about the week left behind
  };

  const sidePanel =
    side === "assistant" ? (
      <AssistantPanel
        start={start}
        end={end}
        rangeLabel={weekLabel}
        turns={turns}
        onTurns={setTurns}
        onClose={() => setWanted(null)}
        onPlanChanged={loadPlan}
      />
    ) : side === "dishes" ? (
      <DishLibrary
        dishes={dishes}
        draggable={roomy}
        onEdit={(dish) => setDishTarget({ mode: "open", dishId: dish.id })}
        onNew={() => setDishTarget({ mode: "new" })}
      />
    ) : null;

  return (
    <DndContext
      sensors={sensors}
      collisionDetection={pointerWithin}
      onDragStart={onDragStart}
      onDragEnd={onDragEnd}
      onDragCancel={() => setDragging(null)}
    >
      <Box sx={{ p: { xs: 1.5, md: 2.5 }, display: "flex", gap: 2, alignItems: "flex-start" }}>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          {/* Week and actions */}
          <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap", mb: 1.5 }}>
            {/* On a phone the week gets a row of its own. */}
            <Box sx={{ display: "flex", alignItems: "center", flex: { xs: "1 1 100%", sm: "0 0 auto" } }}>
              <IconButton onClick={() => changeWeek(-7)} aria-label="Vorige Woche">
                <ChevronLeftIcon />
              </IconButton>
              <Typography
                variant="h6"
                sx={{ flex: 1, minWidth: { sm: 290 }, textAlign: "center", fontSize: { xs: "1rem", sm: "1.25rem" } }}
              >
                {weekLabel}
              </Typography>
              <IconButton onClick={() => changeWeek(7)} aria-label="Nächste Woche">
                <ChevronRightIcon />
              </IconButton>
            </Box>
            {!isThisWeek && (
              <Button
                size="small"
                onClick={() => {
                  setMonday(mondayOf(today()));
                  setTurns([]);
                }}
              >
                Heute
              </Button>
            )}
            {loading && <CircularProgress size={18} />}
            <Box sx={{ flex: 1 }} />
            {!roomy && (
              <Button size="small" startIcon={<MenuBookIcon />} onClick={() => setWanted("dishes")}>
                Gerichte
              </Button>
            )}
            <Button
              variant={side === "assistant" ? "contained" : "outlined"}
              color="secondary"
              size={roomy ? "medium" : "small"}
              startIcon={<AutoAwesomeIcon />}
              onClick={() => setWanted(side === "assistant" ? null : "assistant")}
            >
              Mit KI planen
            </Button>
            <Button
              variant="outlined"
              size={roomy ? "medium" : "small"}
              startIcon={<ShoppingCartIcon />}
              onClick={() => setNeedsOpen(true)}
            >
              Einkauf
            </Button>
          </Box>

          {/* Whose plan */}
          <Box sx={{ display: "flex", alignItems: "center", gap: 0.75, flexWrap: "wrap", mb: 1.5 }}>
            <Chip
              label="Alle"
              color={personFilter === null ? "primary" : "default"}
              variant={personFilter === null ? "filled" : "outlined"}
              onClick={() => setPersonFilter(null)}
            />
            {persons.map((person) => (
              <Chip
                key={person.id}
                icon={<PersonDot name={person.name} color={colors[person.id] ?? "#888"} />}
                label={person.name}
                variant={personFilter === person.id ? "filled" : "outlined"}
                onClick={() => setPersonFilter(personFilter === person.id ? null : person.id)}
                sx={
                  personFilter === person.id
                    ? { borderColor: colors[person.id], border: "1px solid" }
                    : undefined
                }
              />
            ))}
            {persons.length === 0 && !loading && (
              <Typography variant="body2" color="text.secondary">
                Leg unter „Personen“ an, wer mitisst – dann lässt sich der Plan pro Person führen.
              </Typography>
            )}
          </Box>

          {error && (
            <Alert severity="error" sx={{ mb: 1.5 }}>
              {error}
            </Alert>
          )}

          {proposals.length > 0 && (
            <Alert
              severity="info"
              icon={<AutoAwesomeIcon fontSize="inherit" />}
              sx={{ mb: 1.5, alignItems: "center", "& .MuiAlert-message": { flex: 1, py: 0.5 } }}
            >
              {/* Text and buttons side by side, stacked where that doesn't fit. */}
              <Box sx={{ display: "flex", alignItems: "center", flexWrap: "wrap", columnGap: 1 }}>
                <Box sx={{ flex: "1 1 220px" }}>
                  {proposals.length === 1 ? "1 Vorschlag" : `${proposals.length} Vorschläge`} der KI in
                  dieser Woche (gestrichelt).
                </Box>
                <Box>
                  <Button size="small" color="success" onClick={() => accept()}>
                    Alle übernehmen
                  </Button>
                  <Button size="small" color="inherit" onClick={() => discard()}>
                    Verwerfen
                  </Button>
                </Box>
              </Box>
            </Alert>
          )}

          <WeekGrid
            days={days}
            entries={visible}
            persons={persons}
            colors={colors}
            onOpen={setOpenEntry}
            onAdd={(day, slot) => setAddCell({ day, slot })}
            onAccept={(entry) => accept([entry.id])}
            onDiscard={(entry) => discard([entry.id])}
          />

          <Typography variant="caption" color="text.secondary" component="div" sx={{ mt: 1.5 }}>
            Ziehen verschiebt, mit gedrückter Strg-Taste kopiert. Klick öffnet den Eintrag, das Plus
            in einer Zelle fügt hinzu. Auf dem Handy lange drücken, dann ziehen.
          </Typography>
        </Box>

        {roomy && sidePanel && (
          <Paper
            variant="outlined"
            sx={{
              width: side === "assistant" ? 370 : 270,
              flexShrink: 0,
              position: "sticky",
              top: 12,
              p: side === "assistant" ? 0 : 1.5,
              // App bar and page padding above, a little air below.
              height: "calc(100vh - 104px)",
              minHeight: 320,
              display: "flex",
              flexDirection: "column",
              overflow: "hidden",
            }}
          >
            {sidePanel}
          </Paper>
        )}
      </Box>

      {/* On narrow screens the side panel opens over the plan. */}
      <Dialog open={!roomy && side !== null} onClose={() => setWanted(null)} fullScreen>
        {side === "dishes" && (
          <IconButton
            onClick={() => setWanted(null)}
            aria-label="Schließen"
            sx={{ position: "absolute", right: 8, top: 8, zIndex: 1 }}
          >
            <CloseIcon />
          </IconButton>
        )}
        <DialogContent
          sx={{ p: side === "assistant" ? 0 : 2, pt: side === "dishes" ? 6 : 0, display: "flex", flexDirection: "column" }}
        >
          {!roomy && sidePanel}
        </DialogContent>
      </Dialog>

      <DragOverlay dropAnimation={null}>
        {dragging?.kind === "entry" && (
          <EntryCard entry={dragging.entry} persons={persons} colors={colors} floating />
        )}
        {dragging?.kind === "dish" && (
          <Box
            sx={{
              p: "6px 10px",
              borderRadius: 1.5,
              bgcolor: "#333",
              boxShadow: "0 6px 20px rgba(0,0,0,0.6)",
              fontWeight: 600,
              fontSize: "0.875rem",
              cursor: "grabbing",
            }}
          >
            {dragging.title}
          </Box>
        )}
      </DragOverlay>

      <AddEntryDialog
        cell={addCell}
        dishes={dishes}
        persons={persons}
        colors={colors}
        defaultPersonIds={defaultPersonIds}
        onClose={() => setAddCell(null)}
        onCreate={(input) => {
          setAddCell(null);
          createEntry(input);
        }}
        onNewDish={(name) => {
          if (addCell) setPlanAfterSave({ ...addCell, personIds: defaultPersonIds });
          setAddCell(null);
          setDishTarget({ mode: "new", initial: { name } });
        }}
      />

      <EntryDialog
        entry={openEntry}
        persons={persons}
        colors={colors}
        onClose={() => setOpenEntry(null)}
        onSave={saveEntry}
        onDelete={removeEntry}
        onDuplicate={(entry, day) => {
          setOpenEntry(null);
          copyEntry(entry, { day, slot: entry.slot });
        }}
        onAccept={(entry) => accept([entry.id])}
        onOpenDish={(dishId) => setDishTarget({ mode: "open", dishId })}
      />

      <DishDialog
        target={dishTarget}
        onClose={() => {
          setDishTarget(null);
          setPlanAfterSave(null);
        }}
        onSaved={(dish) => {
          loadDishes();
          if (planAfterSave) {
            const { personIds, ...cell } = planAfterSave;
            setPlanAfterSave(null);
            createEntry({ ...cell, dish_id: dish.id, person_ids: personIds });
          } else {
            loadPlan(); // a rename shows on the entries
          }
        }}
        onDeleted={() => {
          setOpenEntry(null);
          loadDishes();
          loadPlan();
        }}
      />

      <NeedsDialog
        open={needsOpen}
        // Nothing to buy for days gone by: this week counts from today.
        start={isThisWeek && today() > start ? today() : start}
        end={end}
        onClose={() => setNeedsOpen(false)}
      />
    </DndContext>
  );
};

export default PlannerPage;
