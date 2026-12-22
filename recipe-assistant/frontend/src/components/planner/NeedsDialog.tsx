import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  CircularProgress,
  ClickAwayListener,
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
import AutoFixHighIcon from "@mui/icons-material/AutoFixHigh";
import RemoveIcon from "@mui/icons-material/Remove";
import ShoppingCartIcon from "@mui/icons-material/ShoppingCart";
import { getNeeds, linkIngredient, needsToCart, RequestError, runGroomer } from "../../api/client";
import { useGroomerReady, waitForGroomer } from "../../hooks/useGroomer";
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

/** What a list for the cart was counted from: with another state it is out of date. */
const stateOf = (needs: NeedsResponse) =>
  JSON.stringify([
    needs.picnic_live,
    needs.items.map((i) => [i.picnic_id, i.missing, i.in_cart, i.stock, i.incoming]).sort(),
  ]);

/** Packs to put into the cart by the new list, after a person went over the old one. */
const adjusted = (item: NeedItem, before: NeedItem | undefined, count: number | undefined) => {
  if (!before || count === undefined || count === before.missing) return item.missing;
  return count > before.missing ? Math.max(count, item.missing) : Math.min(count, item.missing);
};

/** The groomer linked an ingredient of this row and asks to check it. A tap
 *  (or click) keeps the hint open until the next tap elsewhere: on phones the
 *  hover a tooltip waits for ends right after the tap. */
const UnsureMark = () => {
  const [hovered, setHovered] = useState(false);
  const [pinned, setPinned] = useState(false);
  return (
    <ClickAwayListener onClickAway={() => setPinned(false)}>
      <Tooltip
        title="Automatisch zugeordnet, bitte prüfen"
        open={hovered || pinned}
        onOpen={() => setHovered(true)}
        onClose={() => setHovered(false)}
        disableTouchListener
      >
        <Box
          component="span"
          role="button"
          tabIndex={0}
          aria-label="Automatisch zugeordnet, bitte prüfen"
          onClick={() => setPinned((p) => !p)}
          sx={{
            display: "inline-flex",
            alignItems: "center",
            justifyContent: "center",
            width: 16,
            height: 16,
            ml: 0.75,
            borderRadius: "50%",
            bgcolor: "warning.main",
            color: "warning.contrastText",
            fontSize: "0.7rem",
            fontWeight: 700,
            lineHeight: 1,
            verticalAlign: "text-bottom",
            cursor: "help",
          }}
        >
          ?
        </Box>
      </Tooltip>
    </ClickAwayListener>
  );
};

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
          {item.unsure && <UnsureMark />}
          <Typography component="span" variant="caption" color="text.secondary" sx={{ ml: 0.75 }}>
            {[item.unit_quantity, formatPrice(item.price_cents)].filter(Boolean).join(" · ")}
          </Typography>
        </Typography>
        <Typography variant="caption" color="text.secondary" component="div">
          {fmtPacks(item.packs)} Pck. für {usesText(item.uses)}
        </Typography>
        {/* Already part of "Vorrat": says where the number comes from. */}
        {item.equivalent_stock.length > 0 && (
          <Typography variant="caption" color="text.secondary" component="div">
            zählt mit: {hintText(item.equivalent_stock)}
          </Typography>
        )}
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
  const [assigning, setAssigning] = useState(false);
  const groomerReady = useGroomerReady(open);
  // Waiting for a groomer run ends when the dialog closes.
  const openRef = useRef(open);
  useEffect(() => {
    openRef.current = open;
  }, [open]);

  useEffect(() => {
    if (open) {
      setStart(initialStart);
      setEnd(initialEnd);
    }
  }, [open, initialStart, initialEnd]);

  // Only the newest request may fill the dialog: the range can change while
  // one is on its way, and the cart is filled from what the dialog shows.
  const loadSeq = useRef(0);
  const shown = useRef<NeedsResponse | null>(null);
  const validRange = !!start && !!end && end >= start;
  /** Count again; the answer now shown, or null when there is no new one.
   *  Selects exactly what is missing, or keeps to what a person changed. */
  const load = useCallback(async (keepChanges = false): Promise<NeedsResponse | null> => {
    const seq = ++loadSeq.current;
    if (!validRange) {
      setLoading(false);
      return null;
    }
    setLoading(true);
    setError("");
    try {
      const loaded = await getNeeds(start, end, includeProposed);
      if (seq !== loadSeq.current) return null;
      const before = keepChanges ? shown.current?.items : undefined;
      shown.current = loaded;
      setNeeds(loaded);
      setCounts((counts) =>
        Object.fromEntries(
          loaded.items.map((i) => [
            i.picnic_id,
            adjusted(i, before?.find((b) => b.picnic_id === i.picnic_id), counts[i.picnic_id]),
          ])
        )
      );
      return loaded;
    } catch (e) {
      if (seq === loadSeq.current) setError(errorText(e));
      return null;
    } finally {
      if (seq === loadSeq.current) setLoading(false);
    }
  }, [start, end, validRange, includeProposed]);
  // What waited for an answer (a groomer run, the cart, a link) counts the
  // range shown by then, not the one it started with.
  const loadRef = useRef(load);
  useEffect(() => {
    loadRef.current = load;
  }, [load]);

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
  // The list on screen belongs to the range in the fields.
  const upToDate = !loading && !error && validRange && needs?.start === start && needs.end === end;
  const total = chosen.reduce((sum, { item, count }) => sum + (item.price_cents ?? 0) * count, 0);
  const packs = chosen.reduce((sum, { count }) => sum + count, 0);

  /** Let the groomer link the ingredients now, then count again. Already
   *  running: wait for that run; switched off: only the server's sentence. */
  const assignNow = async () => {
    setAssigning(true);
    try {
      const answer = await runGroomer();
      if (!answer.started && answer.message) notify(answer.message, "info");
      const status = await waitForGroomer(() => !openRef.current);
      if (status === null) return; // closed meanwhile
      const run = status.last_run;
      const problem = run?.error ?? run?.tasks.ingredients?.error;
      if (problem) notify(problem, "warning");
      const counted = await loadRef.current();
      if (!problem && counted?.unlinked.some((row) => row.auto_pending)) {
        notify(
          run?.picnic_waiting
            ? "Picnic wird geschont: Die übrigen Zutaten folgen von selbst."
            : "Noch sind nicht alle Zutaten zugeordnet. Der Rest folgt bei einem späteren Durchgang der Pflege.",
          "info"
        );
      }
    } catch (e) {
      notify(errorText(e), "error");
    } finally {
      setAssigning(false);
    }
  };

  const toCart = async () => {
    if (!needs) return;
    setSending(true);
    try {
      // The list may have been open for a while, and the household is more than one person.
      const now = await loadRef.current(true);
      if (!now) return; // the dialog says why
      if (stateOf(now) !== stateOf(needs)) {
        notify(
          "Es hat sich etwas geändert, deshalb wurde nichts in den Korb gelegt. Bitte die Liste noch einmal ansehen.",
          "info"
        );
        return;
      }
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
      await loadRef.current();
    } catch (e) {
      notify(errorText(e), "error");
      // Refused as a whole, nothing was sent and the person's changes hold;
      // otherwise part of it may be in the cart.
      await loadRef.current(e instanceof RequestError && e.status === 409);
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
                {/* Only where the groomer will still try; the other rows say so themselves.
                    Switched off or without a key it links nothing, so nothing is promised. */}
                {groomerReady && needs.unlinked.some((row) => row.auto_pending) && (
                  <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap", mb: 1 }}>
                    <Typography variant="body2" sx={{ flex: "1 1 180px" }}>
                      Wird automatisch zugeordnet.
                    </Typography>
                    <Button
                      size="small"
                      variant="outlined"
                      onClick={assignNow}
                      disabled={assigning}
                      startIcon={assigning ? <CircularProgress size={14} color="inherit" /> : <AutoFixHighIcon />}
                    >
                      Jetzt zuordnen
                    </Button>
                  </Box>
                )}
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
                      {groomerReady && !row.auto_pending && (
                        <Typography variant="caption" color="text.secondary" component="div">
                          Wird nicht automatisch zugeordnet.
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
              disabled={sending || !upToDate || chosen.length === 0 || !needs?.picnic_live}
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
            await loadRef.current();
          } catch (e) {
            notify(errorText(e), "error");
          }
        }}
      />
    </Dialog>
  );
};

export default NeedsDialog;
