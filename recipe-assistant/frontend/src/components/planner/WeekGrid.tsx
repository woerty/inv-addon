import { forwardRef, Fragment, type HTMLAttributes } from "react";
import { Box, IconButton, Paper, Tooltip, Typography, useMediaQuery } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import AddIcon from "@mui/icons-material/Add";
import CheckIcon from "@mui/icons-material/Check";
import CloseIcon from "@mui/icons-material/Close";
import NotesIcon from "@mui/icons-material/Notes";
import { useDraggable, useDroppable } from "@dnd-kit/core";
import type { MealSlot, Person, PlanEntry } from "../../types";
import {
  SLOTS,
  SLOT_LABELS,
  cellId,
  dayMonth,
  today,
  weekdayLong,
  weekdayShort,
} from "./plannerUtils";

/** What a drag carries; read back in the page's onDragEnd. */
export type DragData =
  | { kind: "entry"; entry: PlanEntry }
  | { kind: "dish"; dishId: number; title: string };

export const PersonDot = ({ name, color, size = 18 }: { name: string; color: string; size?: number }) => (
  <Tooltip title={name}>
    <Box
      component="span"
      sx={{
        width: size,
        height: size,
        borderRadius: "50%",
        bgcolor: color,
        color: "#111",
        fontSize: size * 0.6,
        fontWeight: 700,
        lineHeight: 1,
        display: "inline-flex",
        alignItems: "center",
        justifyContent: "center",
        flexShrink: 0,
      }}
    >
      {name.trim().charAt(0).toUpperCase()}
    </Box>
  </Tooltip>
);

interface CardProps extends HTMLAttributes<HTMLDivElement> {
  entry: PlanEntry;
  persons: Person[];
  colors: Record<number, string>;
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
};

export const EntryCard = forwardRef<HTMLDivElement, CardProps>(
  ({ entry, persons, colors, ghost, floating, onAccept, onDiscard, ...rest }, ref) => (
    <Box
      ref={ref}
      {...rest}
      sx={{
        p: "5px 7px",
        borderRadius: 1.5,
        bgcolor: entry.proposed ? "rgba(255, 152, 0, 0.10)" : "#2a2a2a",
        border: "1px solid",
        borderStyle: entry.proposed ? "dashed" : "solid",
        borderColor: entry.proposed ? "secondary.main" : "transparent",
        opacity: ghost ? 0.3 : 1,
        boxShadow: floating ? "0 6px 20px rgba(0,0,0,0.6)" : "none",
        cursor: floating ? "grabbing" : "grab",
        userSelect: "none",
        // Lets the page scroll under a finger; a long press starts the drag.
        touchAction: "manipulation",
        "&:hover": { bgcolor: entry.proposed ? "rgba(255, 152, 0, 0.16)" : "#333" },
      }}
    >
      <Typography
        variant="body2"
        sx={{
          fontWeight: 600,
          lineHeight: 1.25,
          display: "-webkit-box",
          WebkitLineClamp: 3,
          WebkitBoxOrient: "vertical",
          overflow: "hidden",
          overflowWrap: "anywhere",
        }}
      >
        {entry.title}
      </Typography>
      <Box sx={{ display: "flex", alignItems: "center", gap: 0.4, mt: 0.5, minHeight: 18 }}>
        {persons
          .filter((p) => entry.person_ids.includes(p.id))
          .map((p) => (
            <PersonDot key={p.id} name={p.name} color={colors[p.id] ?? "#888"} />
          ))}
        {entry.servings != null && (
          <Typography variant="caption" color="text.secondary" sx={{ ml: 0.3, lineHeight: 1 }}>
            {entry.servings} Port.
          </Typography>
        )}
        {entry.note && (
          <Tooltip title={entry.note}>
            <NotesIcon sx={{ fontSize: 15, color: "text.secondary", ml: 0.3 }} />
          </Tooltip>
        )}
        {entry.proposed && onAccept && onDiscard && (
          <Box sx={{ ml: "auto", display: "flex" }}>
            <Tooltip title="Vorschlag übernehmen">
              <IconButton
                size="small"
                color="success"
                sx={{ p: 0.2 }}
                {...noDrag}
                onClick={(e) => {
                  e.stopPropagation();
                  onAccept(entry);
                }}
              >
                <CheckIcon sx={{ fontSize: 17 }} />
              </IconButton>
            </Tooltip>
            <Tooltip title="Vorschlag verwerfen">
              <IconButton
                size="small"
                sx={{ p: 0.2 }}
                {...noDrag}
                onClick={(e) => {
                  e.stopPropagation();
                  onDiscard(entry);
                }}
              >
                <CloseIcon sx={{ fontSize: 17 }} />
              </IconButton>
            </Tooltip>
          </Box>
        )}
      </Box>
    </Box>
  )
);
EntryCard.displayName = "EntryCard";

interface GridProps {
  days: string[];
  /** Already filtered to what should be visible. */
  entries: PlanEntry[];
  persons: Person[];
  colors: Record<number, string>;
  onOpen: (entry: PlanEntry) => void;
  onAdd: (day: string, slot: MealSlot) => void;
  onAccept: (entry: PlanEntry) => void;
  onDiscard: (entry: PlanEntry) => void;
}

type CellHandlers = Pick<GridProps, "persons" | "colors" | "onOpen" | "onAdd" | "onAccept" | "onDiscard">;

const DraggableEntry = ({ entry, ...handlers }: { entry: PlanEntry } & CellHandlers) => {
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
      persons={handlers.persons}
      colors={handlers.colors}
      ghost={isDragging}
      onAccept={handlers.onAccept}
      onDiscard={handlers.onDiscard}
      onClick={() => handlers.onOpen(entry)}
    />
  );
};

const Cell = ({
  day,
  slot,
  entries,
  ...handlers
}: { day: string; slot: MealSlot; entries: PlanEntry[] } & CellHandlers) => {
    const { setNodeRef, isOver } = useDroppable({ id: cellId(day, slot), data: { day, slot } });
    const isToday = day === today();
    return (
      <Box
        ref={setNodeRef}
        sx={{
          flex: 1,
          minWidth: 0,
          minHeight: { xs: 46, md: 104 },
          p: 0.5,
          borderRadius: 2,
          border: "1px solid",
          borderColor: isOver ? "primary.main" : "divider",
          bgcolor: isOver
            ? "rgba(3, 169, 244, 0.14)"
            : isToday
              ? "rgba(3, 169, 244, 0.05)"
              : "background.paper",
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
          aria-label={`Eintrag hinzufügen: ${weekdayLong(day)} ${SLOT_LABELS[slot]}`}
          onClick={() => handlers.onAdd(day, slot)}
          sx={{
            alignSelf: "center",
            mt: entries.length ? 0 : "auto",
            mb: entries.length ? 0 : "auto",
            p: 0.3,
            // Always visible where there is no hover (touch); on hover otherwise.
            opacity: { xs: 0.55, md: 0 },
            "@media (hover: none)": { opacity: 0.55 },
            transition: "opacity 120ms",
          }}
        >
          <AddIcon fontSize="small" />
        </IconButton>
      </Box>
    );
};

const SlotLabel = ({ slot }: { slot: MealSlot }) => (
  <Typography
    variant="caption"
    color="text.secondary"
    sx={{ fontWeight: 700, textTransform: "uppercase", letterSpacing: "0.06em", pt: 0.8 }}
  >
    {SLOT_LABELS[slot]}
  </Typography>
);

/** The week as a grid: days across, meals down. On narrow screens the days
 *  stack and each shows its three meals as rows. */
const WeekGrid = ({ days, entries, ...handlers }: GridProps) => {
  const theme = useTheme();
  const wide = useMediaQuery(theme.breakpoints.up("md"), { noSsr: true });
  const now = today();

  const inCell = (day: string, slot: MealSlot) =>
    entries.filter((e) => e.day === day && e.slot === slot);

  if (!wide) {
    return (
      <Box>
        {days.map((day) => (
          <Paper
            key={day}
            variant="outlined"
            sx={{ p: 1, mb: 1, borderColor: day === now ? "primary.main" : "divider" }}
          >
            <Typography
              variant="subtitle1"
              sx={{ fontWeight: 700, mb: 0.5, color: day === now ? "primary.main" : "text.primary" }}
            >
              {weekdayLong(day)}, {dayMonth(day)}
            </Typography>
            {SLOTS.map((slot) => (
              <Box key={slot} sx={{ display: "flex", gap: 1, mb: 0.5 }}>
                <Box sx={{ width: 92, flexShrink: 0 }}>
                  <SlotLabel slot={slot} />
                </Box>
                <Cell day={day} slot={slot} entries={inCell(day, slot)} {...handlers} />
              </Box>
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
            {dayMonth(day)}
          </Typography>
        </Box>
      ))}
      {SLOTS.map((slot) => (
        <Fragment key={slot}>
          <SlotLabel slot={slot} />
          {days.map((day) => (
            <Cell key={day} day={day} slot={slot} entries={inCell(day, slot)} {...handlers} />
          ))}
        </Fragment>
      ))}
    </Box>
  );
};

export default WeekGrid;
