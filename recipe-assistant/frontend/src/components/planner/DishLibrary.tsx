import { useMemo, useState } from "react";
import { Box, Button, ButtonBase, IconButton, InputAdornment, TextField, Tooltip, Typography } from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import EditIcon from "@mui/icons-material/Edit";
import EventIcon from "@mui/icons-material/Event";
import LinkOffIcon from "@mui/icons-material/LinkOff";
import MenuBookIcon from "@mui/icons-material/MenuBook";
import SearchIcon from "@mui/icons-material/Search";
import { useDraggable } from "@dnd-kit/core";
import type { Dish } from "../../types";
import EmptyState from "../common/EmptyState";
import type { DragData } from "./WeekGrid";

/** Ingredients that would be bought but have no Picnic product yet. */
export const unlinkedCount = (dish: Dish): number =>
  dish.ingredients.filter((i) => !i.staple && !i.picnic_id).length;

const sizeText = (dish: Dish) =>
  `${dish.servings} Port. · ${dish.ingredients.length} ${dish.ingredients.length === 1 ? "Zutat" : "Zutaten"}`;

const DishName = ({ dish }: { dish: Dish }) => (
  <Typography variant="body2" sx={{ fontWeight: 600, overflowWrap: "anywhere", hyphens: "auto", lineHeight: 1.3 }}>
    {dish.name}
  </Typography>
);

/** A dish beside the week plan, to be dragged into it. */
const DraggableDish = ({ dish, onOpen }: { dish: Dish; onOpen: (dish: Dish) => void }) => {
  const data: DragData = { kind: "dish", dishId: dish.id, title: dish.name };
  const { attributes, listeners, setNodeRef, isDragging } = useDraggable({ id: `dish:${dish.id}`, data });
  const unlinked = unlinkedCount(dish);
  return (
    <Box
      ref={setNodeRef}
      {...listeners}
      {...attributes}
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 0.5,
        p: "4px 0 4px 10px",
        mb: 0.5,
        borderRadius: 1.5,
        bgcolor: "background.tile",
        opacity: isDragging ? 0.3 : 1,
        cursor: "grab",
        userSelect: "none",
        touchAction: "manipulation",
        "&:hover": { bgcolor: "background.tileHover" },
      }}
    >
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <DishName dish={dish} />
        <Typography variant="caption" color="text.secondary">
          {sizeText(dish)}
        </Typography>
      </Box>
      {unlinked > 0 && (
        <Tooltip title={`${unlinked} ohne Picnic-Produkt – fehlt im Einkauf`}>
          <LinkOffIcon sx={{ fontSize: 17, color: "warning.main" }} />
        </Tooltip>
      )}
      <IconButton
        aria-label={`${dish.name} öffnen`}
        onMouseDown={(e) => e.stopPropagation()}
        onTouchStart={(e) => e.stopPropagation()}
        onClick={() => onOpen(dish)}
        sx={{ width: 44, height: 44 }}
      >
        <EditIcon sx={{ fontSize: 17 }} />
      </IconButton>
    </Box>
  );
};

/** A dish on its page: a tap opens it, the button plans it. */
const DishRow = ({
  dish,
  onOpen,
  onPlan,
}: {
  dish: Dish;
  onOpen: (dish: Dish) => void;
  onPlan: (dish: Dish) => void;
}) => {
  const unlinked = unlinkedCount(dish);
  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "stretch",
        borderRadius: 1.5,
        bgcolor: "background.tile",
        overflow: "hidden",
        "&:hover": { bgcolor: "background.tileHover" },
      }}
    >
      <ButtonBase
        onClick={() => onOpen(dish)}
        sx={{ flex: 1, minWidth: 0, minHeight: 56, display: "block", textAlign: "left", px: 1.5, py: 1 }}
      >
        <DishName dish={dish} />
        <Typography variant="caption" color="text.secondary" component="div">
          {sizeText(dish)}
          {unlinked > 0 && (
            <Box component="span" sx={{ color: "warning.main" }}>
              {" "}
              · {unlinked} ohne Produkt
            </Box>
          )}
        </Typography>
      </ButtonBase>
      <Button
        aria-label={`${dish.name} einplanen`}
        startIcon={<EventIcon />}
        onClick={() => onPlan(dish)}
        sx={{ flexShrink: 0, px: 1.5, borderRadius: 0 }}
      >
        Einplanen
      </Button>
    </Box>
  );
};

type Props = {
  dishes: Dish[];
  onOpen: (dish: Dish) => void;
  onNew: () => void;
  /** Fills a page and plans a dish by its button; without it the list stands
   *  beside the week plan and is dragged from. */
  onPlan?: (dish: Dish) => void;
};

/** The household's saved dishes. */
const DishLibrary = ({ dishes, onOpen, onNew, onPlan }: Props) => {
  const [query, setQuery] = useState("");
  const shown = useMemo(() => {
    const q = query.trim().toLowerCase();
    return q ? dishes.filter((d) => d.name.toLowerCase().includes(q)) : dishes;
  }, [dishes, query]);

  const newButton = (
    <Button variant={onPlan ? "contained" : "text"} startIcon={<AddIcon />} onClick={onNew} sx={{ minHeight: 44, flexShrink: 0 }}>
      Neu
    </Button>
  );
  const search = (
    <TextField
      size="small"
      placeholder="Gericht suchen"
      value={query}
      onChange={(e) => setQuery(e.target.value)}
      fullWidth
      slotProps={{
        htmlInput: { "aria-label": "Gericht suchen" },
        input: {
          sx: { minHeight: 44 },
          startAdornment: (
            <InputAdornment position="start">
              <SearchIcon fontSize="small" />
            </InputAdornment>
          ),
        },
      }}
    />
  );
  const nothing =
    dishes.length === 0 ? (
      <EmptyState
        icon={<MenuBookIcon />}
        title="Noch keine Gerichte"
        text="Leg eins an oder lass die KI planen – übernommene Vorschläge landen hier."
      />
    ) : shown.length === 0 ? (
      <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
        Nichts gefunden.
      </Typography>
    ) : null;

  if (onPlan) {
    return (
      <>
        <Box sx={{ display: "flex", gap: 1, mb: 2 }}>
          {search}
          {newButton}
        </Box>
        <Box
          sx={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(min(100%, 340px), 1fr))", gap: 1 }}
        >
          {shown.map((dish) => (
            <DishRow key={dish.id} dish={dish} onOpen={onOpen} onPlan={onPlan} />
          ))}
        </Box>
        {nothing}
      </>
    );
  }

  return (
    <Box sx={{ display: "flex", flexDirection: "column", minHeight: 0, height: "100%" }}>
      <Box sx={{ display: "flex", alignItems: "center", mb: 1 }}>
        <Typography variant="subtitle2" color="text.secondary" sx={{ flex: 1 }}>
          Gerichte
        </Typography>
        {newButton}
      </Box>
      {search}
      <Box sx={{ overflowY: "auto", flex: 1, minHeight: 0, mt: 1 }}>
        {shown.map((dish) => (
          <DraggableDish key={dish.id} dish={dish} onOpen={onOpen} />
        ))}
        {nothing}
      </Box>
      {dishes.length > 0 && (
        <Typography variant="caption" color="text.secondary" sx={{ mt: 1 }}>
          In den Plan ziehen.
        </Typography>
      )}
    </Box>
  );
};

export default DishLibrary;
