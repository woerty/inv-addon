import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  IconButton,
  Switch,
  TextField,
  Tooltip,
  Typography,
  useMediaQuery,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";
import AddIcon from "@mui/icons-material/Add";
import RemoveIcon from "@mui/icons-material/Remove";
import ShoppingCartIcon from "@mui/icons-material/ShoppingCart";
import { getNeeds, linkIngredient, needsToCart } from "../../api/client";
import type { NeedItem, NeedUse, NeedsResponse, StockHint, UnlinkedNeed } from "../../types";
import { PICNIC_IMG_BG } from "../../utils/picnic";
import { formatPrice } from "../../utils/format";
import { useNotification } from "../NotificationProvider";
import LinkDialog from "./LinkDialog";
import { addDays, errorText, fmtPacks, weekdayShort } from "./plannerUtils";

const usesText = (uses: NeedUse[]) =>
  uses.map((u) => `${u.title} (${weekdayShort(u.day)})`).join(", ");

const hintText = (hints: StockHint[]) =>
  hints.map((h) => `${h.name} ×${h.quantity}`).join(", ");

const Count = ({ label, value }: { label: string; value: number }) => (
  <Box sx={{ textAlign: "center", width: 52, opacity: value ? 1 : 0.4 }}>
    <Typography variant="body2" sx={{ fontWeight: 700, lineHeight: 1.2 }}>
      {value}
    </Typography>
    <Typography variant="caption" color="text.secondary" sx={{ fontSize: "0.65rem" }}>
      {label}
    </Typography>
  </Box>
);

const ItemRow = ({
  item,
  count,
  onCount,
}: {
  item: NeedItem;
  /** Packs to put into the cart; 0 = leave it out. */
  count: number;
  onCount: (count: number) => void;
}) => (
  <Box
    sx={{
      display: "flex",
      alignItems: "center",
      columnGap: 1,
      flexWrap: "wrap",
      py: 1,
      borderBottom: "1px solid",
      borderColor: "divider",
      opacity: count === 0 ? 0.6 : 1,
    }}
  >
    <Box sx={{ display: "flex", alignItems: "center", gap: 1, flex: "1 1 280px", minWidth: 0 }}>
      <Checkbox
        size="small"
        checked={count > 0}
        onChange={(e) => onCount(e.target.checked ? Math.max(1, item.missing) : 0)}
        sx={{ p: 0.5 }}
      />
      <Box
        sx={{ width: 40, height: 40, borderRadius: 1, bgcolor: PICNIC_IMG_BG, flexShrink: 0, overflow: "hidden" }}
      >
        {item.image_url && (
          <img src={item.image_url} alt="" width={40} height={40} style={{ objectFit: "contain" }} />
        )}
      </Box>
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Typography variant="body2" sx={{ fontWeight: 600 }}>
          {item.name}
          <Typography component="span" variant="caption" color="text.secondary" sx={{ ml: 0.75 }}>
            {[item.unit_quantity, formatPrice(item.price_cents)].filter(Boolean).join(" · ")}
          </Typography>
        </Typography>
        <Typography variant="caption" color="text.secondary" component="div">
          {fmtPacks(item.packs)} Pck. für {usesText(item.uses)}
        </Typography>
        {item.similar_stock.length > 0 && (
          <Typography variant="caption" color="warning.main" component="div">
            Ähnliches im Vorrat: {hintText(item.similar_stock)}
          </Typography>
        )}
      </Box>
    </Box>
    {/* Numbers and stepper stay together; on a phone they drop below the product. */}
    <Box sx={{ display: "flex", alignItems: "center", ml: "auto" }}>
      <Count label="Bedarf" value={item.needed} />
      <Count label="Vorrat" value={item.stock} />
      <Count label="Korb" value={item.in_cart} />
      <Count label="bestellt" value={item.incoming} />
      <IconButton size="small" onClick={() => onCount(Math.max(0, count - 1))} aria-label="weniger">
        <RemoveIcon fontSize="small" />
      </IconButton>
      <Typography sx={{ width: 22, textAlign: "center", fontWeight: 700 }}>{count}</Typography>
      <IconButton size="small" onClick={() => onCount(Math.min(30, count + 1))} aria-label="mehr">
        <AddIcon fontSize="small" />
      </IconButton>
    </Box>
  </Box>
);

/** What the plan needs bought for a stretch of days, against stock, cart and
 *  open orders -- a list to look over, then put into the Picnic cart. The
 *  order itself is sent from the Picnic page, as always. */
const NeedsDialog = ({
  open,
  start: initialStart,
  end: initialEnd,
  onClose,
}: {
  open: boolean;
  start: string;
  end: string;
  onClose: () => void;
}) => {
  const { notify } = useNotification();
  const theme = useTheme();
  const narrow = useMediaQuery(theme.breakpoints.down("sm"), { noSsr: true });
  const [start, setStart] = useState(initialStart);
  const [end, setEnd] = useState(initialEnd);
  const [includeProposed, setIncludeProposed] = useState(false);
  const [needs, setNeeds] = useState<NeedsResponse | null>(null);
  const [counts, setCounts] = useState<Record<string, number>>({});
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [sending, setSending] = useState(false);
  const [linking, setLinking] = useState<UnlinkedNeed | null>(null);

  useEffect(() => {
    if (open) {
      setStart(initialStart);
      setEnd(initialEnd);
    }
  }, [open, initialStart, initialEnd]);

  const load = useCallback(async () => {
    if (!start || !end || end < start) return;
    setLoading(true);
    setError("");
    try {
      const loaded = await getNeeds(start, end, includeProposed);
      setNeeds(loaded);
      // Preselect exactly what is missing; the household adjusts from there.
      setCounts(Object.fromEntries(loaded.items.map((i) => [i.picnic_id, i.missing])));
    } catch (e) {
      setError(errorText(e));
    } finally {
      setLoading(false);
    }
  }, [start, end, includeProposed]);

  useEffect(() => {
    if (open) load();
  }, [open, load]);

  const chosen = useMemo(
    () =>
      (needs?.items ?? [])
        .map((item) => ({ item, count: counts[item.picnic_id] ?? 0 }))
        .filter(({ count }) => count > 0),
    [needs, counts]
  );
  const total = chosen.reduce((sum, { item, count }) => sum + (item.price_cents ?? 0) * count, 0);
  const packs = chosen.reduce((sum, { count }) => sum + count, 0);

  const toCart = async () => {
    setSending(true);
    try {
      const result = await needsToCart(
        chosen.map(({ item, count }) => ({ picnic_id: item.picnic_id, count }))
      );
      if (result.failed.length > 0) {
        const names = result.failed
          .map((f) => needs?.items.find((i) => i.picnic_id === f.picnic_id)?.name ?? f.picnic_id)
          .join(", ");
        notify(`${result.added.length} im Korb. Nicht geklappt: ${names}`, "warning");
      } else {
        notify(`${result.added.length} Artikel liegen im Picnic-Korb`, "success");
      }
      await load();
    } catch (e) {
      const text = errorText(e);
      notify(text.startsWith("picnic_") ? "Picnic ist nicht angemeldet." : text, "error");
    } finally {
      setSending(false);
    }
  };

  return (
    <Dialog open={open} onClose={onClose} fullWidth maxWidth="md" fullScreen={narrow}>
      <DialogTitle>Einkauf für den Plan</DialogTitle>
      <DialogContent dividers>
        <Box sx={{ display: "flex", gap: 1.5, alignItems: "center", flexWrap: "wrap", mb: 2 }}>
          <TextField
            size="small"
            type="date"
            label="von"
            value={start}
            onChange={(e) => setStart(e.target.value)}
            slotProps={{ inputLabel: { shrink: true } }}
          />
          <TextField
            size="small"
            type="date"
            label="bis"
            value={end}
            onChange={(e) => setEnd(e.target.value)}
            error={end < start}
            slotProps={{ inputLabel: { shrink: true } }}
          />
          <Button size="small" onClick={() => setEnd(addDays(end, 7))} disabled={!end}>
            + 1 Woche
          </Button>
          <FormControlLabel
            control={
              <Switch
                size="small"
                checked={includeProposed}
                onChange={(e) => setIncludeProposed(e.target.checked)}
              />
            }
            label={<Typography variant="body2">Vorschläge mitrechnen</Typography>}
          />
          {loading && <CircularProgress size={20} />}
        </Box>

        {error && <Alert severity="error">{error}</Alert>}

        {needs && (
          <>
            <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
              {needs.entries === 1 ? "1 geplantes Gericht" : `${needs.entries} geplante Gerichte`} im Zeitraum
              {needs.entries_without_dish > 0 &&
                `, dazu ${needs.entries_without_dish} Einträge ohne Rezept (zählen nicht)`}
              . Der Vorrat zählt ganze Packungen – ob eine angebrochene noch reicht, weiß die App
              nicht.
            </Typography>
            {!needs.picnic_live && (
              <Alert severity="warning" sx={{ mb: 1 }}>
                {needs.picnic_error} Korb und offene Bestellungen sind deshalb nicht abgezogen.
              </Alert>
            )}

            {needs.items.length === 0 && needs.unlinked.length === 0 && (
              <Typography sx={{ py: 3 }} color="text.secondary">
                Für diesen Zeitraum ist nichts zu kaufen: Es sind keine Gerichte mit Zutaten geplant.
              </Typography>
            )}

            {needs.items.map((item) => (
              <ItemRow
                key={item.picnic_id}
                item={item}
                count={counts[item.picnic_id] ?? 0}
                onCount={(count) => setCounts((c) => ({ ...c, [item.picnic_id]: count }))}
              />
            ))}

            {needs.unlinked.length > 0 && (
              <>
                <Typography variant="subtitle2" color="warning.main" sx={{ mt: 3, mb: 0.5 }}>
                  Ohne Picnic-Produkt
                </Typography>
                <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
                  Diese Zutaten kann die App weder zählen noch in den Korb legen. Einmal zuordnen
                  gilt für alle Gerichte mit derselben Zutat.
                </Typography>
                {needs.unlinked.map((row) => (
                  <Box
                    key={row.name}
                    sx={{
                      display: "flex",
                      alignItems: "center",
                      gap: 1,
                      py: 0.75,
                      borderBottom: "1px solid",
                      borderColor: "divider",
                    }}
                  >
                    <Box sx={{ flex: 1, minWidth: 0 }}>
                      <Typography variant="body2" sx={{ fontWeight: 600 }}>
                        {row.name}
                        <Typography component="span" variant="caption" color="text.secondary" sx={{ ml: 0.75 }}>
                          {row.amounts.join(" + ")}
                        </Typography>
                      </Typography>
                      <Typography variant="caption" color="text.secondary" component="div">
                        für {usesText(row.uses)}
                      </Typography>
                      {row.similar_stock.length > 0 && (
                        <Typography variant="caption" color="warning.main" component="div">
                          Im Vorrat: {hintText(row.similar_stock)}
                        </Typography>
                      )}
                    </Box>
                    <Button size="small" onClick={() => setLinking(row)}>
                      Zuordnen
                    </Button>
                  </Box>
                ))}
              </>
            )}
          </>
        )}
      </DialogContent>
      <DialogActions sx={{ flexWrap: "wrap" }}>
        <Typography
          variant="body2"
          color="text.secondary"
          sx={{ mr: "auto", pl: 1, flex: { xs: "1 1 100%", sm: "0 1 auto" } }}
        >
          {packs > 0
            ? `${packs} ${packs === 1 ? "Packung" : "Packungen"}${total > 0 ? ` · etwa ${formatPrice(total)}` : ""}`
            : ""}
        </Typography>
        <Button onClick={onClose}>Schließen</Button>
        <Tooltip title="Legt die gewählten Mengen in den Korb. Bestellt wird damit noch nichts.">
          <span>
            <Button
              variant="contained"
              startIcon={sending ? <CircularProgress size={16} /> : <ShoppingCartIcon />}
              onClick={toCart}
              disabled={sending || chosen.length === 0 || !needs?.picnic_live}
            >
              In den Picnic-Korb
            </Button>
          </span>
        </Tooltip>
      </DialogActions>

      <LinkDialog
        ingredient={linking ? linking.name : null}
        amount={linking?.amounts.join(" + ")}
        onClose={() => setLinking(null)}
        onPick={async (choice) => {
          const id = linking?.ingredient_ids[0];
          setLinking(null);
          if (id === undefined) return;
          try {
            await linkIngredient(id, { ...choice, same_name: true });
            await load();
          } catch (e) {
            notify(errorText(e), "error");
          }
        }}
      />
    </Dialog>
  );
};

export default NeedsDialog;
