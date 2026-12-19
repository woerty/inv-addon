import { useMemo, useState } from "react";
import { Box, Button, IconButton, InputAdornment, TextField, Tooltip, Typography } from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import EditIcon from "@mui/icons-material/Edit";
import LinkOffIcon from "@mui/icons-material/LinkOff";
import SearchIcon from "@mui/icons-material/Search";
import { useDraggable } from "@dnd-kit/core";
import type { Dish } from "../../types";
import type { DragData } from "./WeekGrid";

/** Ingredients that would be bought but have no Picnic product yet. */
export const unlinkedCount = (dish: Dish): number =>
  dish.ingredients.filter((i) => !i.staple && !i.picnic_id).length;

const DishRow = ({
  dish,
  draggable,
  onEdit,
}: {
  dish: Dish;
  draggable: boolean;
  onEdit: (dish: Dish) => void;
}) => {
  const data: DragData = { kind: "dish", dishId: dish.id, title: dish.name };
  const { attributes, listeners, setNodeRef, isDragging } = useDraggable({
    id: `dish:${dish.id}`,
    data,
    disabled: !draggable,
  });
  const unlinked = unlinkedCount(dish);
  return (
    <Box
      ref={setNodeRef}
      {...(draggable ? listeners : {})}
      {...(draggable ? attributes : {})}
      onClick={draggable ? undefined : () => onEdit(dish)}
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 0.5,
        p: "6px 6px 6px 10px",
        mb: 0.5,
        borderRadius: 1.5,
        bgcolor: "#2a2a2a",
        opacity: isDragging ? 0.3 : 1,
        cursor: draggable ? "grab" : "pointer",
        userSelect: "none",
        touchAction: "manipulation",
        "&:hover": { bgcolor: "#333" },
      }}
    >
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Typography variant="body2" sx={{ fontWeight: 600, overflowWrap: "anywhere", lineHeight: 1.25 }}>
          {dish.name}
        </Typography>
        <Typography variant="caption" color="text.secondary">
          {dish.servings} Port. · {dish.ingredients.length} Zutaten
        </Typography>
      </Box>
      {unlinked > 0 && (
        <Tooltip title={`${unlinked} Zutat(en) ohne Picnic-Produkt – fehlen im Einkauf`}>
          <LinkOffIcon sx={{ fontSize: 17, color: "warning.main" }} />
        </Tooltip>
      )}
      <IconButton
        size="small"
        aria-label={`${dish.name} bearbeiten`}
        onMouseDown={(e) => e.stopPropagation()}
        onTouchStart={(e) => e.stopPropagation()}
        onClick={(e) => {
          e.stopPropagation();
          onEdit(dish);
        }}
      >
        <EditIcon sx={{ fontSize: 17 }} />
      </IconButton>
    </Box>
  );
};

/** The household's saved dishes: searched, edited, and (on wide screens)
 *  dragged into the week. */
const DishLibrary = ({
  dishes,
  draggable,
  onEdit,
  onNew,
}: {
  dishes: Dish[];
  draggable: boolean;
  onEdit: (dish: Dish) => void;
  onNew: () => void;
}) => {
  const [query, setQuery] = useState("");
  const shown = useMemo(() => {
    const q = query.trim().toLowerCase();
    return q ? dishes.filter((d) => d.name.toLowerCase().includes(q)) : dishes;
  }, [dishes, query]);

  return (
    <Box sx={{ display: "flex", flexDirection: "column", minHeight: 0, height: "100%" }}>
      <Box sx={{ display: "flex", alignItems: "center", mb: 1 }}>
        <Typography variant="subtitle2" color="text.secondary" sx={{ flex: 1 }}>
          Gerichte
        </Typography>
        <Button size="small" startIcon={<AddIcon />} onClick={onNew}>
          Neu
        </Button>
      </Box>
      <TextField
        size="small"
        placeholder="Suchen"
        value={query}
        onChange={(e) => setQuery(e.target.value)}
        sx={{ mb: 1 }}
        slotProps={{
          input: {
            startAdornment: (
              <InputAdornment position="start">
                <SearchIcon fontSize="small" />
              </InputAdornment>
            ),
          },
        }}
      />
      <Box sx={{ overflowY: "auto", flex: 1, minHeight: 0 }}>
        {shown.map((dish) => (
          <DishRow key={dish.id} dish={dish} draggable={draggable} onEdit={onEdit} />
        ))}
        {dishes.length === 0 && (
          <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
            Noch keine Gerichte. Leg eins an oder lass die KI planen – übernommene Vorschläge
            landen hier.
          </Typography>
        )}
        {dishes.length > 0 && shown.length === 0 && (
          <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
            Nichts gefunden.
          </Typography>
        )}
      </Box>
      {draggable && dishes.length > 0 && (
        <Typography variant="caption" color="text.secondary" sx={{ mt: 1 }}>
          In den Plan ziehen.
        </Typography>
      )}
    </Box>
  );
};

export default DishLibrary;
