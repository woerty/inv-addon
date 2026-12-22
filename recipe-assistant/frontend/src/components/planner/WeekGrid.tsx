import { forwardRef, Fragment, useState, type HTMLAttributes, type KeyboardEvent, type Ref } from "react";
import { Box, Button, IconButton, Paper, Tooltip, Typography } from "@mui/material";
import { alpha } from "@mui/material/styles";
import AddIcon from "@mui/icons-material/Add";
import CheckIcon from "@mui/icons-material/Check";
import CloseIcon from "@mui/icons-material/Close";
import ExpandLessIcon from "@mui/icons-material/ExpandLess";
import ExpandMoreIcon from "@mui/icons-material/ExpandMore";
import NotesIcon from "@mui/icons-material/Notes";
import { useDraggable, useDroppable } from "@dnd-kit/core";
import type { MealSlot, Person, PlanEntry } from "../../types";
import { formatDayMonth, formatWeekday } from "../../utils/format";
import PersonDot from "./PersonDot";
import { SLOTS, SLOT_LABELS, cellId, weekdayShort } from "./plannerUtils";

/** What a drag carries; read back in the page's onDragEnd. */
export type DragData =
  | { kind: "entry"; entry: PlanEntry }
  | { kind: "dish"; dishId: number; title: string };

interface CardProps extends HTMLAttributes<HTMLDivElement> {
  entry: PlanEntry;
  persons: Person[];
  colors: Record<number, string>;
  /** Across the whole list of a day instead of in a narrow cell: the note is
   *  written out, the buttons are made for a finger. */
  wide?: boolean;
  /** The original stays in place, faded, while its copy follows the pointer. */
  ghost?: boolean;
  /** The copy that follows the pointer. */
  floating?: boolean;
  onAccept?: (entry: PlanEntry) => void;
  onDiscard?: (entry: PlanEntry) => void;
}

/** Keeps a press on a button inside a card from starting a drag of the card. */
const noDrag = {
  onMouseDown: (e: React.MouseEvent) => e.stopPropagation(),
  onTouchStart: (e: React.TouchEvent) => e.stopPropagation(),
  onKeyDown: (e: React.KeyboardEvent) => e.stopPropagation(),
};

/** Small beside a mouse, 44 px under a finger. */
const cardButton = (wide?: boolean) =>
  wide
    ? { width: 44, height: 44 }
    : { width: 26, height: 26, p: 0, "@media (pointer: coarse)": { width: 44, height: 44 } };

export const EntryCard = forwardRef<HTMLDivElement, CardProps>(
  ({ entry, persons, colors, wide, ghost, floating, onAccept, onDiscard, ...rest }, ref) => {
    const dots = persons
      .filter((p) => entry.person_ids.includes(p.id))
      .map((p) => (
        <PersonDot key={p.id} name={p.name} color={colors[p.id] ?? "text.secondary"} size={wide ? 20 : 18} />
      ));
    const servings = entry.servings != null ? `${entry.servings} Port.` : "";
    const answers = entry.proposed && onAccept && onDiscard && (
      <Box sx={{ ml: "auto", display: "flex", flexShrink: 0 }}>
        <Tooltip title="Vorschlag übernehmen">
          <IconButton
            color="success"
            aria-label={`Vorschlag ${entry.title} übernehmen`}
            sx={cardButton(wide)}
            {...noDrag}
            onClick={(e) => {
              e.stopPropagation();
              onAccept(entry);
            }}
          >
            <CheckIcon sx={{ fontSize: wide ? 22 : 17 }} />
          </IconButton>
        </Tooltip>
        <Tooltip title="Vorschlag verwerfen">
          <IconButton
            aria-label={`Vorschlag ${entry.title} verwerfen`}
            sx={cardButton(wide)}
            {...noDrag}
            onClick={(e) => {
              e.stopPropagation();
              onDiscard(entry);
            }}
          >
            <CloseIcon sx={{ fontSize: wide ? 22 : 17 }} />
          </IconButton>
        </Tooltip>
      </Box>
    );
    return (
      <Box
        ref={ref}
        {...rest}
        sx={{
          p: wide ? "6px 10px" : "5px 7px",
          borderRadius: 1.5,
          bgcolor: (theme) => (entry.proposed ? alpha(theme.palette.secondary.main, 0.1) : theme.palette.background.tile),
          border: "1px solid",
          borderStyle: entry.proposed ? "dashed" : "solid",
          borderColor: entry.proposed ? "secondary.main" : "transparent",
          opacity: ghost ? 0.3 : 1,
          boxShadow: floating ? 8 : "none",
          cursor: floating ? "grabbing" : "grab",
          userSelect: "none",
          WebkitTouchCallout: "none",
          // Lets the page scroll under a finger; a long press starts the drag.
          touchAction: "manipulation",
          "&:hover": {
            bgcolor: (theme) =>
              entry.proposed ? alpha(theme.palette.secondary.main, 0.16) : theme.palette.background.tileHover,
          },
          ...(wide && { display: "flex", alignItems: "center", gap: 1, minHeight: 44 }),
        }}
      >
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography
            variant="body2"
            sx={{
              fontWeight: 600,
              lineHeight: wide ? 1.35 : 1.25,
              ...(!wide && { fontSize: "0.8125rem" }),
              display: "-webkit-box",
              WebkitLineClamp: 3,
              WebkitBoxOrient: "vertical",
              overflow: "hidden",
              overflowWrap: "anywhere",
              hyphens: "auto",
            }}
          >
            {entry.title}
          </Typography>
          {wide && (servings || entry.note) && (
            <Typography variant="caption" color="text.secondary" component="div" sx={{ overflowWrap: "anywhere" }}>
              {[servings, entry.note].filter(Boolean).join(" · ")}
            </Typography>
          )}
        </Box>
        {wide ? (
          <>
            <Box sx={{ display: "flex", gap: 0.5, flexShrink: 0 }}>{dots}</Box>
            {answers}
          </>
        ) : (
          <Box sx={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 0.4, mt: 0.5, minHeight: 18 }}>
            {dots}
            {servings && (
              <Typography variant="caption" color="text.secondary" sx={{ ml: 0.3, lineHeight: 1 }}>
                {servings}
              </Typography>
            )}
            {entry.note && (
              <Tooltip title={entry.note}>
                <NotesIcon sx={{ fontSize: 15, color: "text.secondary", ml: 0.3 }} />
              </Tooltip>
            )}
            {answers}
          </Box>
        )}
      </Box>
    );
  }
);
EntryCard.displayName = "EntryCard";

interface CellHandlers {
  persons: Person[];
  colors: Record<number, string>;
  onOpen: (entry: PlanEntry) => void;
  onAdd: (day: string, slot: MealSlot) => void;
  onAccept: (entry: PlanEntry) => void;
  onDiscard: (entry: PlanEntry) => void;
}

interface GridProps extends CellHandlers {
  days: string[];
  /** Already filtered to what should be visible. */
  entries: PlanEntry[];
  now: string;
  /** Days side by side; without it they stand below each other. */
  wide: boolean;
  /** The card of today, where the days stand below each other. */
  todayRef: Ref<HTMLDivElement>;
}

const DraggableEntry = ({ entry, wide, ...handlers }: { entry: PlanEntry; wide?: boolean } & CellHandlers) => {
  const data: DragData = { kind: "entry", entry };
  const { attributes, listeners, setNodeRef, isDragging } = useDraggable({
    id: `entry:${entry.id}`,
    data,
  });
  return (
    <EntryCard
      ref={setNodeRef}
      {...listeners}
      {...attributes}
      entry={entry}
      wide={wide}
      persons={handlers.persons}
      colors={handlers.colors}
      ghost={isDragging}
      onAccept={handlers.onAccept}
      onDiscard={handlers.onDiscard}
      onClick={() => handlers.onOpen(entry)}
      onKeyDown={(e: KeyboardEvent) => {
        if (e.key === "Enter") handlers.onOpen(entry);
      }}
    />
  );
};

type CellProps = { day: string; slot: MealSlot; entries: PlanEntry[] } & CellHandlers;

const addLabel = (day: string, slot: MealSlot) => `Eintrag hinzufügen: ${formatWeekday(day)} ${SLOT_LABELS[slot]}`;

/** A cell of the grid. */
const Cell = ({ day, slot, entries, isToday, ...handlers }: CellProps & { isToday: boolean }) => {
  const { setNodeRef, isOver } = useDroppable({ id: cellId(day, slot), data: { day, slot } });
  return (
    <Box
      ref={setNodeRef}
      sx={{
        flex: 1,
        minWidth: 0,
        minHeight: 104,
        p: 0.5,
        borderRadius: 2,
        border: "1px solid",
        borderColor: isOver ? "primary.main" : "divider",
        bgcolor: (theme) =>
          isOver
            ? alpha(theme.palette.primary.main, 0.14)
            : isToday
              ? alpha(theme.palette.primary.main, 0.05)
              : theme.palette.background.paper,
        display: "flex",
        flexDirection: "column",
        gap: 0.5,
        transition: "background-color 120ms, border-color 120ms",
        "&:hover .planner-add": { opacity: 1 },
      }}
    >
      {entries.map((entry) => (
        <DraggableEntry key={entry.id} entry={entry} {...handlers} />
      ))}
      <IconButton
        className="planner-add"
        size="small"
        aria-label={addLabel(day, slot)}
        onClick={() => handlers.onAdd(day, slot)}
        sx={{
          alignSelf: "center",
          mt: entries.length ? 0 : "auto",
          mb: entries.length ? 0 : "auto",
          p: 0.3,
          // On hover, and always visible where there is none (touch).
          opacity: 0,
          "&:focus-visible": { opacity: 1 },
          "@media (hover: none)": { opacity: 0.7, width: 44, height: 44 },
          transition: "opacity 120ms",
        }}
      >
        <AddIcon fontSize="small" />
      </IconButton>
    </Box>
  );
};

/** One meal of a day in the list: its name and the plus in one line, what
 *  there is to eat below. */
const Meal = ({ day, slot, entries, ...handlers }: CellProps) => {
  const { setNodeRef, isOver } = useDroppable({ id: cellId(day, slot), data: { day, slot } });
  return (
    <Box
      ref={setNodeRef}
      sx={{
        px: 1,
        pb: entries.length ? 1 : 0,
        borderTop: 1,
        borderColor: "divider",
        bgcolor: (theme) => (isOver ? alpha(theme.palette.primary.main, 0.14) : "transparent"),
        transition: "background-color 120ms",
      }}
    >
      <Box sx={{ display: "flex", alignItems: "center", pl: 0.5 }}>
        <Typography variant="body2" color="text.secondary" sx={{ flex: 1 }}>
          {SLOT_LABELS[slot]}
        </Typography>
        <IconButton
          aria-label={addLabel(day, slot)}
          onClick={() => handlers.onAdd(day, slot)}
          sx={{ width: 44, height: 44, color: "text.secondary" }}
        >
          <AddIcon />
        </IconButton>
      </Box>
      <Box sx={{ display: "flex", flexDirection: "column", gap: 0.75 }}>
        {entries.map((entry) => (
          <DraggableEntry key={entry.id} entry={entry} wide {...handlers} />
        ))}
      </Box>
    </Box>
  );
};

/** The week as a grid, days across and meals down; on narrow screens as a
 *  list of days, those of the current week that are over folded away. */
const WeekGrid = ({ days, entries, now, wide, todayRef, ...handlers }: GridProps) => {
  const [allDays, setAllDays] = useState(false);

  const inCell = (day: string, slot: MealSlot) =>
    entries.filter((e) => e.day === day && e.slot === slot);

  if (!wide) {
    const over = days.includes(now) ? days.filter((day) => day < now).length : 0;
    return (
      <Box>
        {over > 0 && (
          <Button
            fullWidth
            color="inherit"
            aria-expanded={allDays}
            endIcon={allDays ? <ExpandLessIcon /> : <ExpandMoreIcon />}
            onClick={() => setAllDays((all) => !all)}
            sx={{ minHeight: 44, mb: 1, color: "text.secondary" }}
          >
            {allDays
              ? "Frühere Tage ausblenden"
              : over === 1
                ? "1 früheren Tag anzeigen"
                : `${over} frühere Tage anzeigen`}
          </Button>
        )}
        {days.slice(allDays ? 0 : over).map((day) => (
          <Paper
            key={day}
            ref={day === now ? todayRef : undefined}
            variant="outlined"
            sx={{
              mb: 1.5,
              overflow: "hidden",
              scrollMarginTop: "8px",
              ...(day === now && { borderColor: "primary.main" }),
            }}
          >
            <Typography
              variant="subtitle1"
              component="h2"
              sx={{ fontWeight: 700, px: 1.5, py: 1, color: day === now ? "primary.main" : "text.primary" }}
            >
              {day === now && "Heute · "}
              {formatWeekday(day)}, {formatDayMonth(day)}
            </Typography>
            {SLOTS.map((slot) => (
              <Meal key={slot} day={day} slot={slot} entries={inCell(day, slot)} {...handlers} />
            ))}
          </Paper>
        ))}
      </Box>
    );
  }

  return (
    <Box
      sx={{
        display: "grid",
        gridTemplateColumns: "92px repeat(7, minmax(0, 1fr))",
        gap: 0.75,
        alignItems: "stretch",
      }}
    >
      <Box />
      {days.map((day) => (
        <Box key={day} sx={{ textAlign: "center", pb: 0.25 }}>
          <Typography
            variant="subtitle2"
            sx={{ color: day === now ? "primary.main" : "text.secondary", lineHeight: 1.3 }}
          >
            {weekdayShort(day)}
          </Typography>
          <Typography
            variant="body2"
            sx={{ fontWeight: 700, color: day === now ? "primary.main" : "text.primary" }}
          >
            {formatDayMonth(day)}
          </Typography>
        </Box>
      ))}
      {SLOTS.map((slot) => (
        <Fragment key={slot}>
          <Typography
            variant="caption"
            color="text.secondary"
            sx={{ fontWeight: 700, textTransform: "uppercase", letterSpacing: "0.06em", pt: 0.8 }}
          >
            {SLOT_LABELS[slot]}
          </Typography>
          {days.map((day) => (
            <Cell key={day} day={day} slot={slot} isToday={day === now} entries={inCell(day, slot)} {...handlers} />
          ))}
        </Fragment>
      ))}
    </Box>
  );
};

export default WeekGrid;
