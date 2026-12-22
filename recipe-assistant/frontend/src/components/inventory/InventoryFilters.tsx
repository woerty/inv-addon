import { useEffect, useRef, useState } from "react";
import { Box, Button, Chip, Menu, MenuItem, Typography } from "@mui/material";
import ArrowDropDownIcon from "@mui/icons-material/ArrowDropDown";
import CheckIcon from "@mui/icons-material/Check";
import SortIcon from "@mui/icons-material/Sort";
import { SORTS, type Sort, type View } from "./stock";

/** So many categories have a chip of their own; the others are in a menu. */
const CATEGORY_CHIPS = 10;
/** Longer ones (whole lists of words from the product database, until the groomer has
 * been there) are in the menu, too. */
const CHIP_LETTERS = 32;

/** Drawn 32 px high, 44 px to tap. */
const TALL = { flexShrink: 0, "&::after": { content: '""', position: "absolute", inset: "-6px 0" } } as const;

type ChoiceProps = { label: string; chosen: boolean; onClick: () => void };

const Choice = ({ label, chosen, onClick }: ChoiceProps) => (
  <Chip
    label={label}
    onClick={onClick}
    aria-pressed={chosen}
    color={chosen ? "primary" : "default"}
    variant={chosen ? "filled" : "outlined"}
    sx={TALL}
  />
);

type Props = {
  view: View;
  places: string[];
  /** The most frequent first. */
  categories: string[];
  /** How many articles pass. */
  count: number;
  onChange: (change: Partial<View>) => void;
};

/** Which articles are shown, and in which order. */
const InventoryFilters = ({ view, places, categories, count, onChange }: Props) => {
  const [more, setMore] = useState<Element | null>(null);
  const [sorting, setSorting] = useState<Element | null>(null);
  const chips = categories.filter((c) => c.length <= CHIP_LETTERS).slice(0, CATEGORY_CHIPS);
  const others = categories.filter((c) => !chips.includes(c));
  const other = others.includes(view.category) ? view.category : null;

  // After a reload the choice may stand outside of the row.
  const row = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const chosen = row.current?.querySelector<HTMLElement>('[aria-pressed="true"]');
    if (row.current && chosen) row.current.scrollLeft = chosen.offsetLeft - row.current.offsetLeft - 16;
  }, []);

  const toggle = (key: "place" | "category", value: string) =>
    onChange({ [key]: view[key] === value ? "" : value });

  return (
    <>
      <Box
        ref={row}
        role="group"
        aria-label="Filter"
        sx={{
          display: "flex",
          gap: 1,
          py: 0.75,
          // To the edges of a phone, so that it shows that there is more.
          mx: { xs: -2, md: 0 },
          px: { xs: 2, md: 0 },
          overflowX: { xs: "auto", md: "visible" },
          flexWrap: { md: "wrap" },
          rowGap: 1.5,
          scrollbarWidth: "none",
          "&::-webkit-scrollbar": { display: "none" },
        }}
      >
        <Choice
          label="Alle"
          chosen={!view.place && !view.category}
          onClick={() => onChange({ place: "", category: "" })}
        />
        {places.map((place) => (
          <Choice
            key={`ort ${place}`}
            label={place}
            chosen={view.place === place}
            onClick={() => toggle("place", place)}
          />
        ))}
        {chips.map((category) => (
          <Choice
            key={`kat ${category}`}
            label={category}
            chosen={view.category === category}
            onClick={() => toggle("category", category)}
          />
        ))}
        {others.length > 0 && (
          <Chip
            label={other ?? "Weitere …"}
            onClick={(e) => setMore(e.currentTarget)}
            onDelete={(e) => setMore(e.currentTarget)}
            deleteIcon={<ArrowDropDownIcon />}
            aria-haspopup="menu"
            aria-pressed={other !== null}
            color={other ? "primary" : "default"}
            variant={other ? "filled" : "outlined"}
            sx={TALL}
          />
        )}
      </Box>
      <Menu
        anchorEl={more}
        open={more !== null}
        onClose={() => setMore(null)}
        slotProps={{ paper: { sx: { maxHeight: "60vh" } } }}
      >
        {others.map((category) => (
          <MenuItem
            key={category}
            selected={category === view.category}
            onClick={() => {
              setMore(null);
              toggle("category", category);
            }}
            sx={{ minHeight: 48, whiteSpace: "normal" }}
          >
            {category}
          </MenuItem>
        ))}
      </Menu>

      <Box sx={{ display: "flex", alignItems: "center", gap: 1, minHeight: 44, mb: 0.5 }}>
        <Typography variant="body2" color="text.secondary" role="status" sx={{ flex: 1, minWidth: 0 }} noWrap>
          {count} Artikel
        </Typography>
        <Chip
          label="Leere ausblenden"
          icon={view.hideEmpty ? <CheckIcon /> : undefined}
          onClick={() => onChange({ hideEmpty: !view.hideEmpty })}
          aria-pressed={view.hideEmpty}
          color={view.hideEmpty ? "primary" : "default"}
          variant={view.hideEmpty ? "filled" : "outlined"}
          sx={TALL}
        />
        <Button
          startIcon={<SortIcon />}
          onClick={(e) => setSorting(e.currentTarget)}
          aria-haspopup="menu"
          aria-label={`Sortieren, jetzt nach: ${SORTS[view.sort]}`}
          sx={{ minHeight: 44, flexShrink: 0 }}
        >
          Sortieren
        </Button>
        <Menu anchorEl={sorting} open={sorting !== null} onClose={() => setSorting(null)}>
          {(Object.keys(SORTS) as Sort[]).map((sort) => (
            <MenuItem
              key={sort}
              selected={sort === view.sort}
              onClick={() => {
                setSorting(null);
                onChange({ sort });
              }}
              sx={{ minHeight: 48 }}
            >
              {SORTS[sort]}
            </MenuItem>
          ))}
        </Menu>
      </Box>
    </>
  );
};

export default InventoryFilters;
