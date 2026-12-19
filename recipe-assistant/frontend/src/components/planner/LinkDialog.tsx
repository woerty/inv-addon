import { useEffect, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  TextField,
  Typography,
} from "@mui/material";
import SearchIcon from "@mui/icons-material/Search";
import { getLinkSuggestions, searchPicnic } from "../../api/client";
import { PICNIC_IMG_BG } from "../../utils/picnic";
import { formatPrice } from "../../utils/format";
import { errorText, parseDecimal } from "./plannerUtils";

export interface LinkChoice {
  picnic_id: string;
  picnic_name: string;
  packs: number;
}

interface Option {
  picnic_id: string;
  name: string;
  unit_quantity: string | null;
  image_url: string | null;
  price_cents: number | null;
  used_before?: boolean;
}

const picnicImage = (imageId: string | null) =>
  imageId
    ? `https://storefront-prod.de.picnicinternational.com/static/images/${imageId}/small.png`
    : null;

const OptionRow = ({ option, onPick }: { option: Option; onPick: () => void }) => (
  <Box
    onClick={onPick}
    sx={{
      display: "flex",
      alignItems: "center",
      gap: 1.5,
      p: 1,
      mb: 0.5,
      borderRadius: 2,
      cursor: "pointer",
      bgcolor: "#2a2a2a",
      "&:hover": { bgcolor: "#333" },
    }}
  >
    <Box
      sx={{
        width: 44,
        height: 44,
        borderRadius: 1,
        bgcolor: PICNIC_IMG_BG,
        flexShrink: 0,
        overflow: "hidden",
      }}
    >
      {option.image_url && (
        <img src={option.image_url} alt="" width={44} height={44} style={{ objectFit: "contain" }} />
      )}
    </Box>
    <Box sx={{ flex: 1, minWidth: 0 }}>
      <Typography variant="body2" sx={{ fontWeight: 600 }}>
        {option.name}
      </Typography>
      <Typography variant="caption" color="text.secondary">
        {[option.unit_quantity, formatPrice(option.price_cents)].filter(Boolean).join(" · ")}
      </Typography>
    </Box>
    {option.used_before && <Chip size="small" label="schon verwendet" color="primary" />}
  </Box>
);

/** Pick the Picnic product an ingredient is bought as, and how many packs of
 *  it one batch of the dish uses. Suggestions come from what the household
 *  already bought; the search asks Picnic once per click. */
const LinkDialog = ({
  ingredient,
  amount,
  packs: initialPacks,
  onClose,
  onPick,
}: {
  /** Name of the ingredient; null closes the dialog. */
  ingredient: string | null;
  amount?: string;
  packs?: number;
  onClose: () => void;
  onPick: (choice: LinkChoice) => void;
}) => {
  const [suggestions, setSuggestions] = useState<Option[]>([]);
  const [results, setResults] = useState<Option[] | null>(null);
  const [query, setQuery] = useState("");
  const [packs, setPacks] = useState("1");
  const [searching, setSearching] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (ingredient === null) return;
    setQuery(ingredient);
    setPacks(String(initialPacks ?? 1).replace(".", ","));
    setResults(null);
    setSuggestions([]);
    setError("");
    let stale = false;
    getLinkSuggestions(ingredient)
      .then((found) => {
        if (!stale) setSuggestions(found);
      })
      .catch(() => {});
    return () => {
      stale = true;
    };
  }, [ingredient, initialPacks]);

  const search = async () => {
    if (!query.trim()) return;
    setSearching(true);
    setError("");
    try {
      const { results: found } = await searchPicnic(query.trim());
      setResults(
        found.slice(0, 12).map((r) => ({
          picnic_id: r.picnic_id,
          name: r.name,
          unit_quantity: r.unit_quantity,
          image_url: picnicImage(r.image_id),
          price_cents: r.price_cents,
        }))
      );
    } catch (e) {
      const text = errorText(e);
      setError(
        text.startsWith("picnic_")
          ? "Picnic ist nicht eingerichtet oder nicht angemeldet."
          : text
      );
    } finally {
      setSearching(false);
    }
  };

  const packsValue = parseDecimal(packs);
  const packsValid = Number.isFinite(packsValue) && packsValue > 0 && packsValue <= 50;
  const pick = (option: Option) => {
    if (packsValid) onPick({ picnic_id: option.picnic_id, picnic_name: option.name, packs: packsValue });
  };

  return (
    <Dialog open={ingredient !== null} onClose={onClose} fullWidth maxWidth="sm">
      <DialogTitle>
        Picnic-Produkt für „{ingredient}“
        {amount ? (
          <Typography variant="body2" color="text.secondary">
            Im Rezept: {amount}
          </Typography>
        ) : null}
      </DialogTitle>
      <DialogContent>
        <TextField
          size="small"
          label="Packungen je Gericht"
          value={packs}
          onChange={(e) => setPacks(e.target.value)}
          error={!packsValid}
          helperText="Wie viel davon ein Gericht verbraucht: 0,5 = halbe Packung. Bruchteile werden über den Plan zusammengezählt."
          sx={{ mt: 1, mb: 2 }}
          fullWidth
        />
        {suggestions.length > 0 && (
          <>
            <Typography variant="subtitle2" color="text.secondary" sx={{ mb: 0.5 }}>
              Bekannte Produkte
            </Typography>
            {suggestions.map((option) => (
              <OptionRow key={option.picnic_id} option={option} onPick={() => pick(option)} />
            ))}
          </>
        )}
        <Box sx={{ display: "flex", gap: 1, mt: 2, mb: 1 }}>
          <TextField
            size="small"
            label="Bei Picnic suchen"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") search();
            }}
            fullWidth
          />
          <Button
            variant="outlined"
            onClick={search}
            disabled={searching || !query.trim()}
            startIcon={searching ? <CircularProgress size={16} /> : <SearchIcon />}
          >
            Suchen
          </Button>
        </Box>
        {error && <Alert severity="warning">{error}</Alert>}
        {results?.map((option) => (
          <OptionRow key={option.picnic_id} option={option} onPick={() => pick(option)} />
        ))}
        {results?.length === 0 && (
          <Typography variant="body2" color="text.secondary">
            Nichts gefunden.
          </Typography>
        )}
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>Abbrechen</Button>
      </DialogActions>
    </Dialog>
  );
};

export default LinkDialog;
