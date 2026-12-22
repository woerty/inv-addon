import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Chip,
  Dialog,
  DialogContent,
  IconButton,
  Link as MuiLink,
  Paper,
  Typography,
  useMediaQuery,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";
import { Link, useLocation, useSearchParams } from "react-router-dom";
import AutoAwesomeIcon from "@mui/icons-material/AutoAwesome";
import ChevronLeftIcon from "@mui/icons-material/ChevronLeft";
import ChevronRightIcon from "@mui/icons-material/ChevronRight";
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
import { useConfirm } from "../components/common/ConfirmProvider";
import ErrorState from "../components/common/ErrorState";
import LoadingState from "../components/common/LoadingState";
import PageBody from "../components/layout/PageBody";
import { createKeptState } from "../hooks/keptState";
import { useKeepSearch } from "../hooks/tabSearch";
import { useNow, useOnReturn } from "../hooks/whileVisible";
import { useNotification } from "../components/NotificationProvider";
import { useRegisterRefresh } from "../components/RefreshProvider";
import AssistantPanel, { type PlannerTurn } from "../components/planner/AssistantPanel";
import type { Cell } from "../components/planner/CellDialog";
import DishDialog, { type DishDialogTarget } from "../components/planner/DishDialog";
import DishLibrary from "../components/planner/DishLibrary";
import { AddEntryDialog, EntryDialog } from "../components/planner/EntryDialogs";
import { CHIP_TAP } from "../components/planner/PersonChips";
import PersonDot from "../components/planner/PersonDot";
import WeekGrid, { EntryCard, type DragData } from "../components/planner/WeekGrid";
import {
  addDays,
  cellName,
  mondayOf,
  personColors,
  rangeLabel,
  readDay,
  toISO,
  weekDays,
  weekNumber,
} from "../components/planner/plannerUtils";
import { errorText, formatDate, formatDayMonth } from "../utils/format";
import type { Dish, Person, PlanEntry, PlanEntryInput, PlanEntryUpdate } from "../types";

const TARGET = { width: 44, height: 44 } as const;
const NO_ENTRIES: PlanEntry[] = [];
const NO_TURNS: PlannerTurn[] = [];

// The conversations about the weeks (by Monday) are still there after a look
// at another page ("Gerichte" is one on a phone) or another week.
const keptTurns = createKeptState<Record<string, PlannerTurn[]>>({});
/** Counts the answers of the planning conversation. */
const keptAnswers = createKeptState(0);

/** The week plan: `/essen?woche=2026-12-21`, without a week the current one,
 *  also when the app stays open into the next. */
const PlannerPage = () => {
  const { notify } = useNotification();
  const confirm = useConfirm();
  const theme = useTheme();
  // Days side by side; then also a column beside them.
  const grid = useMediaQuery(theme.breakpoints.up("md"), { noSsr: true });
  const roomy = useMediaQuery(theme.breakpoints.up("lg"), { noSsr: true });
  const touch = useMediaQuery("(pointer: coarse)", { noSsr: true });

  const now = toISO(useNow());
  const [params, setParams] = useSearchParams();
  const { search } = useLocation();
  useKeepSearch("/essen", search);
  const thisMonday = mondayOf(now);
  const monday = mondayOf(readDay(params.get("woche")) ?? now);
  const isThisWeek = monday === thisMonday;
  const days = useMemo(() => weekDays(monday), [monday]);
  const start = monday;
  const end = addDays(monday, 6);
  // Nothing to buy for days gone by: this week counts from today.
  const needsPath = `/einkauf?von=${isThisWeek ? now : start}&bis=${end}`;

  /** null = not loaded yet (persons: nor failed to). */
  const [persons, setPersons] = useState<Person[] | null>(null);
  const [dishes, setDishes] = useState<Dish[]>([]);
  const [plan, setPlan] = useState<{ start: string; entries: PlanEntry[] } | null>(null);
  const [planError, setPlanError] = useState("");
  const [dishesError, setDishesError] = useState("");
  const everybody = useMemo(() => persons ?? [], [persons]);
  const known = plan?.start === start;
  const entries = known ? plan.entries : NO_ENTRIES;

  /** null = the household's plan; a person id = that person's week. */
  const [personFilter, setPersonFilter] = useState<number | null>(null);
  /** The planning conversation: beside the grid, on narrow screens over it. */
  const [assistantOpen, setAssistantOpen] = useState(false);
  const [dragging, setDragging] = useState<DragData | null>(null);
  const [copying, setCopying] = useState(false);

  const [openEntry, setOpenEntry] = useState<PlanEntry | null>(null);
  const [addCell, setAddCell] = useState<Cell | null>(null);
  const [dishTarget, setDishTarget] = useState<DishDialogTarget | null>(null);
  /** A dish being created from a cell's "+": planned there once it is saved. */
  const [planAfterSave, setPlanAfterSave] = useState<(Cell & { personIds: number[] }) | null>(null);
  const turns = keptTurns.use()[monday] ?? NO_TURNS;

  const colors = useMemo(() => personColors(everybody), [everybody]);
  const defaultPersonIds = useMemo(
    () => (personFilter !== null ? [personFilter] : everybody.map((p) => p.id)),
    [personFilter, everybody]
  );

  // --- Loading ---

  const latest = useRef(0);
  const loadPlan = useCallback(async () => {
    const ticket = ++latest.current;
    try {
      const loaded = await getPlan(start, end);
      if (ticket !== latest.current) return;
      setPlan({ start, entries: loaded });
      setPlanError("");
    } catch (e) {
      if (ticket === latest.current) setPlanError(errorText(e, "Der Wochenplan ließ sich nicht laden."));
    }
  }, [start, end]);

  const loadDishes = useCallback(async () => {
    try {
      setDishes(await getDishes());
      setDishesError("");
    } catch (e) {
      setDishesError(errorText(e, "Die Gerichte ließen sich nicht laden."));
    }
  }, []);

  const loadPersons = useCallback(async () => {
    try {
      setPersons(await getPersons());
    } catch {
      setPersons((before) => before ?? []); // the plan is worth seeing without them
    }
  }, []);

  const loadAll = useCallback(
    () => Promise.all([loadPersons(), loadPlan(), loadDishes()]),
    [loadPersons, loadPlan, loadDishes]
  );

  // Also after each answer of the planning conversation: it may have put
  // proposals into the plan, and may come when the page was left and reopened
  // or the conversation cleared.
  const answers = keptAnswers.use();
  useEffect(() => {
    void loadAll();
  }, [loadAll, answers]);
  useOnReturn(loadAll);
  useRegisterRefresh(loadAll);

  // In the list of days today comes to the upper edge, once per opened week
  // and only when everything above it is there.
  const todayRef = useRef<HTMLDivElement>(null);
  const placed = useRef<string | null>(null);
  const ready = known && persons !== null;
  useLayoutEffect(() => {
    if (!ready || placed.current === monday) return;
    placed.current = monday;
    todayRef.current?.scrollIntoView({ block: "start" });
  }, [ready, monday]);

  /** Run a change; on failure say why and reload, since the screen may be
   *  ahead. Answers whether it went well. */
  const attempt = async (change: () => Promise<void>): Promise<boolean> => {
    try {
      await change();
      return true;
    } catch (e) {
      notify(errorText(e), "error");
      await loadPlan();
      return false;
    }
  };

  const setEntries = (update: (entries: PlanEntry[]) => PlanEntry[]) =>
    setPlan((prev) => prev && { ...prev, entries: update(prev.entries) });
  const upsert = (entry: PlanEntry) =>
    setPlan((prev) => {
      if (!prev) return prev;
      const rest = prev.entries.filter((e) => e.id !== entry.id);
      return { ...prev, entries: mondayOf(entry.day) === prev.start ? [...rest, entry] : rest };
    });

  // --- Changes to the plan ---

  const createEntry = (input: PlanEntryInput) =>
    attempt(async () => {
      // Nobody given = everybody.
      upsert(await createPlanEntry({ ...input, person_ids: input.person_ids?.length ? input.person_ids : undefined }));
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
      upsert(await updatePlanEntry(entry.id, update));
      // Only now: when it fails, what was typed is still there.
      setOpenEntry((now) => (now === entry ? null : now));
    });

  const removeEntry = async (entry: PlanEntry) => {
    const sure = await confirm({ title: `„${entry.title}“ aus dem Plan löschen?`, confirmLabel: "Löschen", danger: true });
    if (!sure) return;
    await attempt(async () => {
      setOpenEntry(null);
      setEntries((prev) => prev.filter((e) => e.id !== entry.id));
      await deletePlanEntry(entry.id);
    });
  };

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

  const discardAll = async () => {
    const sure = await confirm({
      title: proposals.length === 1 ? "Den Vorschlag verwerfen?" : `Alle ${proposals.length} Vorschläge verwerfen?`,
      confirmLabel: "Verwerfen",
      danger: true,
    });
    if (sure) await discard();
  };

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
  // The months written out don't fit a phone's line in every week.
  const range = grid ? rangeLabel(start, end) : `${formatDayMonth(start)} – ${formatDate(end)}`;
  const weekLabel = `KW ${weekNumber(monday)} · ${range}`;

  // In place of the last one: "back" leads out of the plan, not through its weeks.
  const showWeek = (next: string) => setParams(next === thisMonday ? {} : { woche: next }, { replace: true });

  const assistantPanel = (
    <AssistantPanel
      start={start}
      end={end}
      rangeLabel={weekLabel}
      turns={turns}
      onTurns={(update) => keptTurns.set((all) => ({ ...all, [monday]: update(all[monday] ?? NO_TURNS) }))}
      onAnswered={() => keptAnswers.set((n) => n + 1)}
      onClose={() => setAssistantOpen(false)}
    />
  );

  return (
    <DndContext
      sensors={sensors}
      collisionDetection={pointerWithin}
      onDragStart={onDragStart}
      onDragEnd={onDragEnd}
      onDragCancel={() => setDragging(null)}
    >
      <PageBody wide>
        <Box sx={{ display: "flex", gap: 2, alignItems: "flex-start" }}>
          <Box sx={{ flex: 1, minWidth: 0 }}>
            {/* Week and actions */}
            <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap", mb: 1.5 }}>
              {/* On a phone the week gets a row of its own. */}
              <Box sx={{ display: "flex", alignItems: "center", flex: { xs: "1 1 100%", sm: "0 0 auto" } }}>
                <IconButton onClick={() => showWeek(addDays(monday, -7))} aria-label="Vorige Woche" sx={TARGET}>
                  <ChevronLeftIcon />
                </IconButton>
                <Typography
                  variant="h6"
                  component="h2"
                  sx={{ flex: 1, minWidth: { sm: 290 }, textAlign: "center", fontSize: { xs: "1rem", sm: "1.25rem" } }}
                >
                  {weekLabel}
                </Typography>
                <IconButton onClick={() => showWeek(addDays(monday, 7))} aria-label="Nächste Woche" sx={TARGET}>
                  <ChevronRightIcon />
                </IconButton>
              </Box>
              {!isThisWeek && (
                <Button onClick={() => showWeek(thisMonday)} sx={{ minHeight: 44 }}>
                  Heute
                </Button>
              )}
              <Box sx={{ flex: 1 }} />
              <Button
                variant={assistantOpen ? "contained" : "outlined"}
                color="secondary"
                startIcon={<AutoAwesomeIcon />}
                onClick={() => setAssistantOpen((open) => !open)}
                sx={{ minHeight: 44 }}
              >
                Mit KI planen
              </Button>
              <Button
                variant="outlined"
                startIcon={<ShoppingCartIcon />}
                component={Link}
                to={needsPath}
                sx={{ minHeight: 44 }}
              >
                Einkauf
              </Button>
            </Box>

            {/* Whose plan */}
            <Box sx={{ display: "flex", alignItems: "center", columnGap: 1, rowGap: 1.5, flexWrap: "wrap", py: 0.75, mb: 1 }}>
              <Chip
                label="Alle"
                sx={CHIP_TAP}
                color={personFilter === null ? "primary" : "default"}
                variant={personFilter === null ? "filled" : "outlined"}
                onClick={() => setPersonFilter(null)}
              />
              {everybody.map((person) => (
                <Chip
                  key={person.id}
                  icon={<PersonDot name={person.name} color={colors[person.id] ?? "text.secondary"} />}
                  label={person.name}
                  variant={personFilter === person.id ? "filled" : "outlined"}
                  onClick={() => setPersonFilter(personFilter === person.id ? null : person.id)}
                  sx={{
                    ...CHIP_TAP,
                    ...(personFilter === person.id && { border: "1px solid", borderColor: colors[person.id] }),
                  }}
                />
              ))}
              {persons?.length === 0 && (
                <Typography variant="body2" color="text.secondary">
                  Leg unter{" "}
                  <MuiLink component={Link} to="/personen">
                    Personen
                  </MuiLink>{" "}
                  an, wer mitisst – dann lässt sich der Plan pro Person führen.
                </Typography>
              )}
            </Box>

            {(planError || dishesError) && (
              <Box sx={{ mb: 1.5 }}>
                <ErrorState message={planError || dishesError} onRetry={loadAll} />
              </Box>
            )}

            {proposals.length > 0 && (
              <Alert
                severity="info"
                icon={<AutoAwesomeIcon fontSize="inherit" />}
                sx={{ mb: 1.5, alignItems: "center", "& .MuiAlert-message": { flex: 1, py: 0 } }}
              >
                {/* Text and buttons side by side, stacked where that doesn't fit. */}
                <Box sx={{ display: "flex", alignItems: "center", flexWrap: "wrap", columnGap: 1 }}>
                  <Box sx={{ flex: "1 1 220px" }}>
                    {proposals.length === 1 ? "1 Vorschlag" : `${proposals.length} Vorschläge`} der KI in
                    dieser Woche (gestrichelt).
                  </Box>
                  <Box>
                    <Button color="success" onClick={() => accept()} sx={{ minHeight: 44 }}>
                      Alle übernehmen
                    </Button>
                    <Button color="inherit" onClick={discardAll} sx={{ minHeight: 44 }}>
                      Verwerfen
                    </Button>
                  </Box>
                </Box>
              </Alert>
            )}

            {/* The grid keeps its shape while a week loads; the list would jump.
                A week that failed to load must not look like an empty one. */}
            {ready || (grid && !planError) ? (
              <>
                <WeekGrid
                  days={days}
                  entries={visible}
                  now={now}
                  wide={grid}
                  todayRef={todayRef}
                  persons={everybody}
                  colors={colors}
                  onOpen={setOpenEntry}
                  onAdd={(day, slot) => setAddCell({ day, slot })}
                  onAccept={(entry) => accept([entry.id])}
                  onDiscard={(entry) => discard([entry.id])}
                />
                <Typography variant="caption" color="text.secondary" component="div" sx={{ mt: 1.5 }}>
                  {touch ? "Zum Verschieben lange drücken, dann ziehen." : "Ziehen verschiebt, mit Strg kopiert."}
                </Typography>
              </>
            ) : (
              !planError && <LoadingState />
            )}
          </Box>

          {/* With room to spare the dishes are always there to drag from. */}
          {roomy && (
            <Paper
              variant="outlined"
              sx={{
                width: assistantOpen ? 370 : 270,
                flexShrink: 0,
                position: "sticky",
                top: 12,
                p: assistantOpen ? 0 : 1.5,
                // Top bar, tabs and page padding above, a little air below.
                height: "calc(100vh - 150px)",
                minHeight: 320,
                display: "flex",
                flexDirection: "column",
                overflow: "hidden",
              }}
            >
              {assistantOpen ? (
                assistantPanel
              ) : (
                <DishLibrary
                  dishes={dishes}
                  onOpen={(dish) => setDishTarget({ mode: "open", dishId: dish.id })}
                  onNew={() => setDishTarget({ mode: "new" })}
                />
              )}
            </Paper>
          )}
        </Box>
      </PageBody>

      {/* On narrow screens the conversation opens over the plan. */}
      <Dialog open={!roomy && assistantOpen} onClose={() => setAssistantOpen(false)} fullScreen>
        <DialogContent sx={{ p: 0, display: "flex", flexDirection: "column" }}>{!roomy && assistantPanel}</DialogContent>
      </Dialog>

      <DragOverlay dropAnimation={null}>
        {dragging?.kind === "entry" && (
          <EntryCard entry={dragging.entry} persons={everybody} colors={colors} wide={!grid} floating />
        )}
        {dragging?.kind === "dish" && (
          <Box
            sx={{
              p: "6px 10px",
              borderRadius: 1.5,
              bgcolor: "background.tileHover",
              boxShadow: 8,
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
        persons={everybody}
        colors={colors}
        defaultPersonIds={defaultPersonIds}
        onClose={() => setAddCell(null)}
        onCreate={async (input) => {
          if (await createEntry(input)) setAddCell((now) => (now === addCell ? null : now));
        }}
        onNewDish={(name) => {
          if (addCell) setPlanAfterSave({ ...addCell, personIds: defaultPersonIds });
          setAddCell(null);
          setDishTarget({ mode: "new", initial: { name } });
        }}
      />

      <EntryDialog
        entry={openEntry}
        persons={everybody}
        colors={colors}
        onClose={() => setOpenEntry(null)}
        onSave={saveEntry}
        onDelete={removeEntry}
        onCopy={async (entry, cell) => {
          const done = await copyEntry(entry, cell);
          if (done) notify(`Kopiert: ${cellName(cell.day, cell.slot)}`, "success");
          return done;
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
    </DndContext>
  );
};

export default PlannerPage;
