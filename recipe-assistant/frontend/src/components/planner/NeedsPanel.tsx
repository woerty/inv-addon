import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  Alert,
  Box,
  Button,
  ButtonBase,
  CircularProgress,
  Collapse,
  FormControlLabel,
  Switch,
  Typography,
} from "@mui/material";
import AutoFixHighIcon from "@mui/icons-material/AutoFixHigh";
import ExpandMoreIcon from "@mui/icons-material/ExpandMore";
import ShoppingCartIcon from "@mui/icons-material/ShoppingCart";
import { Link } from "react-router-dom";
import { getNeeds, linkIngredient, needsToCart, runGroomer } from "../../api/client";
import { useGroomerReady, waitForGroomer } from "../../hooks/useGroomer";
import { usePicnicStatus } from "../../hooks/usePicnic";
import {
  betweenStockChanges,
  cartRevision,
  fillCart,
  usePicnicCart,
  useWaitingForScans,
} from "../../hooks/usePicnicCart";
import { ANSWER_LIMIT_MS, noAnswer, withLimit } from "../../hooks/sharedData";
import type { NeedItem, NeedUse, NeedsResponse, StockHint, UnlinkedNeed } from "../../types";
import {
  errorText,
  formatDayMonth,
  formatFraction,
  formatPrice,
  isRefusal,
  isUndeliverable,
} from "../../utils/format";
import ActionBar from "../common/ActionBar";
import EmptyState from "../common/EmptyState";
import ErrorState from "../common/ErrorState";
import LoadingState from "../common/LoadingState";
import PicnicImage from "../common/PicnicImage";
import QuantityStepper from "../common/QuantityStepper";
import SectionCard from "../common/SectionCard";
import { useUnsavedChanges } from "../layout/LeaveGuard";
import { useNotification } from "../NotificationProvider";
import { useRegisterRefresh } from "../RefreshProvider";
import LinkDialog from "./LinkDialog";
import { weekdayShort } from "./plannerUtils";

const hintText = (hints: StockHint[]) =>
  hints.map((h) => `${h.name} ×${h.quantity}`).join(", ");

const dayText = (day: string) => `${weekdayShort(day)}, ${formatDayMonth(day)}`;

const turned = (open: boolean) => ({ transform: open ? "rotate(180deg)" : "none", transition: "transform 0.2s" });

/** What an article or an ingredient is needed for, a line per dish and day. */
const Uses = ({ uses, packs }: { uses: NeedUse[]; packs: boolean }) => (
  <>
    {uses.map((use, i) => (
      <Box key={i} sx={{ display: "flex", gap: 1, py: 0.25 }}>
        <Typography variant="body2" sx={{ flex: 1, minWidth: 0, overflowWrap: "anywhere" }}>
          {use.title}
        </Typography>
        <Typography variant="body2" color="text.secondary" sx={{ flexShrink: 0 }}>
          {[dayText(use.day), packs && `${formatFraction(use.packs)} Pck.`].filter(Boolean).join(" · ")}
        </Typography>
      </Box>
    ))}
  </>
);

/** "4 gebraucht · 1 im Vorrat · 1 im Korb" */
const balanceText = ({ needed, stock, in_cart, incoming }: NeedItem) =>
  [
    `${needed} gebraucht`,
    stock > 0 && `${stock} im Vorrat`,
    in_cart > 0 && `${in_cart} im Korb`,
    incoming > 0 && `${incoming} bestellt`,
  ]
    .filter(Boolean)
    .join(" · ");

const ItemRow = ({
  item,
  count,
  onCount,
  disabled,
  withCart,
}: {
  item: NeedItem;
  /** Packs to put into the cart; 0 = leave it out. */
  count: number;
  onCount: (count: number) => void;
  disabled: boolean;
  /** False without Picnic: then there is nothing to choose. */
  withCart: boolean;
}) => {
  const [open, setOpen] = useState(false);
  const usual = Math.max(1, item.missing);
  return (
    <Box sx={{ borderTop: 1, borderColor: "divider" }}>
      <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
        <ButtonBase
          onClick={() => setOpen((o) => !o)}
          aria-expanded={open}
          sx={{
            flex: 1,
            minWidth: 0,
            minHeight: 60,
            py: 1,
            gap: 1.5,
            justifyContent: "flex-start",
            textAlign: "left",
            borderRadius: 1,
            opacity: withCart && count === 0 ? 0.65 : 1,
          }}
        >
          <PicnicImage url={item.image_url} size={44} />
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Typography variant="body2" sx={{ fontWeight: 600, overflowWrap: "anywhere" }}>
              {item.name}
            </Typography>
            <Typography variant="caption" color="text.secondary" component="div">
              {[item.unit_quantity, isUndeliverable(item.price_cents) ? "zuletzt nicht lieferbar" : formatPrice(item.price_cents)]
                .filter(Boolean)
                .join(" · ")}
            </Typography>
            <Typography variant="caption" color="text.secondary" component="div">
              {balanceText(item)}
            </Typography>
            {item.similar_stock.length > 0 && (
              <Typography variant="caption" color="warning.main" component="div">
                Ähnliches im Vorrat: {hintText(item.similar_stock)}
              </Typography>
            )}
            {item.unsure && (
              <Typography variant="caption" color="warning.main" component="div">
                Automatisch zugeordnet, bitte prüfen
              </Typography>
            )}
          </Box>
          <ExpandMoreIcon fontSize="small" sx={{ color: "text.secondary", flexShrink: 0, ...turned(open) }} />
        </ButtonBase>
        {withCart && (
          <Box sx={{ pr: 0.5 }}>
            <QuantityStepper value={count} onChange={onCount} max={30} disabled={disabled} />
          </Box>
        )}
      </Box>
      <Collapse in={open} unmountOnExit>
        <Box sx={{ pb: 1.5, pl: { sm: 7 } }}>
          <Uses uses={item.uses} packs />
          {/* Already part of "im Vorrat": says where the number comes from. */}
          {item.equivalent_stock.length > 0 && (
            <Typography variant="body2" color="text.secondary">
              Im Vorrat zählt mit: {hintText(item.equivalent_stock)}
            </Typography>
          )}
          {withCart && (
            <Button size="small" disabled={disabled} onClick={() => onCount(count > 0 ? 0 : usual)} sx={{ minHeight: 44, px: 0 }}>
              {count > 0 ? "Diesmal nicht kaufen" : `${usual} kaufen`}
            </Button>
          )}
        </Box>
      </Collapse>
    </Box>
  );
};

/** Amounts set by hand, by picnic_id (0 = unticked). Every other line stands at
 *  what is missing. */
type ByHand = Record<string, number>;

/** The list as it is shown: what "In den Warenkorb" would send are its lines
 *  above 0. */
const linesOf = (needs: NeedsResponse | null, byHand: ByHand) =>
  (needs?.items ?? []).map((item) => ({ item, count: byHand[item.picnic_id] ?? item.missing }));

const toSend = (needs: NeedsResponse | null, byHand: ByHand) =>
  linesOf(needs, byHand)
    .filter(({ count }) => count > 0)
    .map(({ item, count }) => ({ picnic_id: item.picnic_id, count }));

const sameLines = (one: ReturnType<typeof toSend>, other: ReturnType<typeof toSend>) => {
  const text = (lines: typeof one) => lines.map((line) => `${line.picnic_id}:${line.count}`).sort().join();
  return text(one) === text(other);
};

/** What still holds of the amounts set by hand once the need was counted anew
 *  (`before` → `now`): not those whose line is gone or was covered meanwhile,
 *  and not those that got into the cart after all (`unanswered`: how many were
 *  in it when they were sent without an answer). The next tap would put them
 *  there twice. */
const stillByHand = (
  byHand: ByHand,
  before: NeedsResponse | null,
  now: NeedsResponse,
  unanswered: Map<string, number> | null
): ByHand => {
  const missing = new Map(before?.items.map((item) => [item.picnic_id, item.missing]));
  const items = new Map(now.items.map((item) => [item.picnic_id, item]));
  return Object.fromEntries(
    Object.entries(byHand).filter(([id]) => {
      const item = items.get(id);
      if (!item || (item.missing === 0 && (missing.get(id) ?? 0) > 0)) return false;
      return !unanswered?.has(id) || unanswered.get(id) === item.in_cart;
    })
  );
};

/** The cart's revision when the need was last counted, by whichever view. It
 *  outlives them, like the cart the backend remembers for a minute: at another
 *  revision Picnic has to be asked again. */
let askedAt: number | null = null;

const NEED_CHANGED = "Der Bedarf hat sich geändert.";

/** What the plan needs bought from `start` to `end`, against stock, cart and
 *  open orders -- a list to look over, then put into the Picnic cart. The order
 *  itself is sent from the cart page, as always. */
const NeedsPanel = ({
  start,
  end,
  range,
}: {
  start: string;
  end: string;
  /** The choice of the days, locked while the list is being sent. */
  range: (locked: boolean) => ReactNode;
}) => {
  const { notify } = useNotification();
  const [includeProposed, setIncludeProposed] = useState(false);
  const [counted, setCounted] = useState<NeedsResponse | null>(null);
  const [byHand, setByHand] = useState<ByHand>({});
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [sending, setSending] = useState(false);
  /** Why the last tap on "In den Warenkorb" sent nothing. */
  const [held, setHeld] = useState("");
  const [linking, setLinking] = useState<UnlinkedNeed | null>(null);
  const [assigning, setAssigning] = useState(false);
  const [showEnough, setShowEnough] = useState(false);
  const groomerReady = useGroomerReady(true);
  const { status: picnic, failed: picnicFailed } = usePicnicStatus();
  // Waiting for a groomer run ends when the page is left.
  const activeRef = useRef(true);
  useEffect(() => {
    activeRef.current = true;
    return () => {
      activeRef.current = false;
    };
  }, []);

  /** The list on screen; not that of other days, while these are counted. */
  const needs = counted?.start === start && counted.end === end ? counted : null;
  useEffect(() => setByHand({}), [start, end]); // another list

  /** The cart's revision at this view's own last count. Another view may have
   *  counted since (one that was left while its tap waited for a scan), but
   *  that is not on screen here. */
  const countedAt = useRef<number | null>(null);
  /** Count the days. `fresh`: Picnic is asked for the cart, also when nothing
   *  we know of has changed it. */
  const count = useCallback(
    (fresh: boolean): Promise<NeedsResponse> => {
      const revision = cartRevision();
      const answer = getNeeds(start, end, includeProposed, fresh || revision !== askedAt);
      askedAt = revision;
      countedAt.current = revision;
      return withLimit(answer, ANSWER_LIMIT_MS, noAnswer());
    },
    [start, end, includeProposed]
  );

  // Only the newest request may fill the list: the days can change while one
  // is on its way, and the cart is filled from what the list shows.
  const loadSeq = useRef(0);
  const shown = useRef<NeedsResponse | null>(null);
  /** Lines sent to the cart without an answer, and how many were in it then. */
  const unanswered = useRef<Map<string, number> | null>(null);
  const show = useCallback((loaded: NeedsResponse) => {
    const before = shown.current;
    const sent = unanswered.current;
    shown.current = loaded;
    if (loaded.picnic_live) unanswered.current = null;
    setCounted(loaded);
    setByHand((now) => stillByHand(now, before, loaded, sent));
  }, []);
  /** Count again; the answer now shown, or null when there is no new one. */
  const load = useCallback(async (fresh = false): Promise<NeedsResponse | null> => {
    const seq = ++loadSeq.current;
    setLoading(true);
    setError("");
    try {
      const loaded = await count(fresh);
      if (seq !== loadSeq.current) return null;
      show(loaded);
      return loaded;
    } catch (e) {
      if (seq === loadSeq.current) setError(errorText(e, "Der Bedarf ließ sich nicht zählen."));
      return null;
    } finally {
      if (seq === loadSeq.current) setLoading(false);
    }
  }, [count, show]);
  // What waited for an answer (a groomer run, the cart, a link) counts the
  // days shown by then, not those it started with.
  const loadRef = useRef(load);
  useEffect(() => {
    loadRef.current = load;
  }, [load]);

  useEffect(() => {
    setHeld(""); // another list
    void load();
  }, [load]);
  useRegisterRefresh(useCallback(() => load(true), [load]));

  // The list counts stock and cart: when they changed or may have (an "add"
  // from the page before was still under way, a scan was answered), it is
  // counted again.
  const { changing, filling, revision } = usePicnicCart();
  const waitingForScans = useWaitingForScans();
  useEffect(() => {
    if (!sending && !filling && revision !== countedAt.current) void loadRef.current();
  }, [sending, filling, revision]);

  const lines = useMemo(() => linesOf(needs, byHand), [needs, byHand]);
  // By what is missing, not by what is chosen: a row stays where it is tapped.
  const missing = lines.filter(({ item }) => item.missing > 0);
  const enough = lines.filter(({ item }) => item.missing === 0);
  const chosen = lines.filter(({ count }) => count > 0);
  // The list on screen may be older than a failed attempt to count again: the
  // tap counts anew anyway.
  const upToDate = !loading && needs !== null;
  const total = chosen.reduce(
    (sum, { item, count }) => sum + (isUndeliverable(item.price_cents) ? 0 : (item.price_cents ?? 0)) * count,
    0
  );
  const packs = chosen.reduce((sum, { count }) => sum + count, 0);
  /** Picnic is there, or may be: whether it is could not be read. */
  const withCart = !!needs?.picnic_live || !!picnic?.enabled || picnicFailed || picnic === null;

  /** Let the groomer link the ingredients now, then count again. Already
   *  running: wait for that run; switched off: only the server's sentence. */
  const assignNow = async () => {
    setAssigning(true);
    try {
      const answer = await runGroomer();
      if (!answer.started && answer.message) notify(answer.message, "info");
      const status = await waitForGroomer(() => !activeRef.current);
      if (status === null) return; // left meanwhile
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

  const setCount = (item: NeedItem, count: number) =>
    setByHand(({ [item.picnic_id]: _, ...others }) =>
      count === item.missing ? others : { ...others, [item.picnic_id]: count }
    );

  /** Sends what the list shows, if a new count comes to the same: the restock
   *  after a scan or another phone may have bought some of it. Otherwise the
   *  list shows the new amounts, and the next tap sends those. */
  const toCart = async () => {
    const items = toSend(needs, byHand);
    const doubtful = unanswered.current;
    // A list loaded from here on (for another range, say) is newer than this
    // tap and stays on screen.
    const seq = ++loadSeq.current;
    const sent = { inCart: null as Map<string, number> | null };
    setLoading(false);
    setSending(true);
    setHeld("");
    const countAnew = async () => {
      const now = await betweenStockChanges(() => count(true));
      if (!now.picnic_live) throw new Error(now.picnic_error ?? "Picnic antwortet nicht.");
      const same = sameLines(items, toSend(now, stillByHand(byHand, needs, now, doubtful)));
      if (seq === loadSeq.current) {
        setError("");
        show(now);
      } else if (!same && activeRef.current) await loadRef.current();
      if (!same) throw new Error(NEED_CHANGED);
      const inCart = new Map(now.items.map((item) => [item.picnic_id, item.in_cart]));
      sent.inCart = new Map(items.map(({ picnic_id }) => [picnic_id, inCart.get(picnic_id) ?? 0]));
    };
    try {
      const result = await fillCart(
        items.length,
        () => needsToCart(items),
        (r) => r.added.length > 0,
        countAnew
      );
      if (result.failed.length > 0) {
        const names = result.failed
          .map((f) => needs?.items.find((i) => i.picnic_id === f.picnic_id)?.name ?? f.picnic_id)
          .join(", ");
        notify(`${result.added.length} im Warenkorb. Nicht geklappt: ${names}`, "warning");
      } else {
        notify(`${result.added.length} Artikel liegen im Warenkorb`, "success");
      }
      const added = new Set(result.added.map((line) => line.picnic_id));
      setByHand((now) => Object.fromEntries(Object.entries(now).filter(([id]) => !added.has(id))));
      if (activeRef.current) await loadRef.current();
    } catch (e) {
      if (sent.inCart === null) {
        const reason = errorText(e, "Der Bedarf ließ sich nicht neu zählen.");
        if (activeRef.current) setHeld(reason);
        else notify(`Nichts in den Warenkorb gelegt: ${reason}`, "warning");
        return;
      }
      notify(errorText(e), "error");
      if (isRefusal(e)) return;
      unanswered.current = sent.inCart; // some of it may be in there
      if (activeRef.current) await loadRef.current();
    } finally {
      setSending(false);
    }
  };

  const adjusted = lines.some(({ item, count }) => count !== item.missing);
  useUnsavedChanges(adjusted && !sending, "Die geänderten Mengen liegen noch nicht im Warenkorb.");

  const rows = (some: typeof lines) =>
    some.map(({ item, count }) => (
      <ItemRow
        key={item.picnic_id}
        item={item}
        count={count}
        disabled={sending}
        withCart={withCart}
        onCount={(next) => setCount(item, next)}
      />
    ));

  return (
    <>
      {range(sending)}
      <Box sx={{ display: "flex", alignItems: "center", gap: 1, minHeight: 44, mb: 1 }}>
        <FormControlLabel
          sx={{ mr: 0, minHeight: 44 }}
          control={
            <Switch checked={includeProposed} disabled={sending} onChange={(e) => setIncludeProposed(e.target.checked)} />
          }
          label={<Typography variant="body2">Vorschläge mitrechnen</Typography>}
        />
        {loading && needs && <CircularProgress size={20} aria-label="Wird neu gezählt" />}
      </Box>

      {error && (
        <Box sx={{ mb: 2 }}>
          <ErrorState message={error} onRetry={() => load(true)} />
        </Box>
      )}
      {!needs && !error && <LoadingState />}

      {needs && (
        <Box sx={{ display: "grid", gridTemplateColumns: "minmax(0, 1fr)", gap: 2, mb: 2 }}>
          {!needs.picnic_live && (
            <Alert
              severity={withCart ? "warning" : "info"}
              sx={{ flexWrap: "wrap", "& .MuiAlert-message": { flex: "1 1 180px" } }}
              action={
                picnic?.needs_login && (
                  <Button color="inherit" size="small" component={Link} to="/einkauf/anmelden" sx={{ minHeight: 44 }}>
                    Bei Picnic anmelden
                  </Button>
                )
              }
            >
              {needs.picnic_error} Warenkorb und offene Bestellungen sind deshalb nicht abgezogen.
            </Alert>
          )}

          {needs.items.length === 0 && needs.unlinked.length === 0 && (
            <EmptyState
              icon={<ShoppingCartIcon />}
              title="Nichts zu kaufen"
              text="In diesen Tagen sind keine Gerichte mit Zutaten geplant."
              action={
                <Button variant="outlined" component={Link} to="/essen" sx={{ minHeight: 44 }}>
                  Zum Wochenplan
                </Button>
              }
            />
          )}

          {needs.items.length > 0 && (
            <SectionCard title={`Fehlt (${missing.length})`}>
              {missing.length > 0 ? (
                rows(missing)
              ) : (
                <Typography color="text.secondary">Alles da, im Warenkorb oder bestellt.</Typography>
              )}
            </SectionCard>
          )}

          {needs.unlinked.length > 0 && (
            <SectionCard title={`Noch ohne Produkt (${needs.unlinked.length})`}>
              <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
                Diese Zutaten kann die App weder zählen noch kaufen. Einmal zugeordnet gilt für alle Gerichte.
              </Typography>
              {/* Only where the groomer will still try; the other rows say so themselves.
                  Switched off or without a key it links nothing, so nothing is promised. */}
              {groomerReady && needs.unlinked.some((row) => row.auto_pending) && (
                <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap", mb: 1 }}>
                  <Typography variant="body2" sx={{ flex: "1 1 180px" }}>
                    Wird automatisch zugeordnet.
                  </Typography>
                  <Button
                    variant="outlined"
                    onClick={assignNow}
                    disabled={assigning}
                    startIcon={assigning ? <CircularProgress size={14} color="inherit" /> : <AutoFixHighIcon />}
                    sx={{ minHeight: 44 }}
                  >
                    Jetzt zuordnen
                  </Button>
                </Box>
              )}
              {needs.unlinked.map((row) => (
                <Box
                  key={row.name}
                  sx={{ display: "flex", alignItems: "center", gap: 1, py: 1, borderTop: 1, borderColor: "divider" }}
                >
                  <Box sx={{ flex: 1, minWidth: 0 }}>
                    <Typography variant="body2" sx={{ fontWeight: 600, overflowWrap: "anywhere" }}>
                      {row.name}
                      <Typography component="span" variant="caption" color="text.secondary" sx={{ ml: 0.75 }}>
                        {row.amounts.join(" + ")}
                      </Typography>
                    </Typography>
                    <Typography variant="caption" color="text.secondary" component="div">
                      für {row.uses.map((use) => `${use.title} (${weekdayShort(use.day)})`).join(", ")}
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
                  <Button onClick={() => setLinking(row)} sx={{ minHeight: 44, flexShrink: 0 }}>
                    Zuordnen
                  </Button>
                </Box>
              ))}
            </SectionCard>
          )}

          {enough.length > 0 && (
            <SectionCard>
              <ButtonBase
                onClick={() => setShowEnough((now) => !now)}
                aria-expanded={showEnough}
                sx={{ width: "100%", minHeight: 44, my: -1, justifyContent: "space-between", color: "text.secondary", borderRadius: 1 }}
              >
                <Typography variant="subtitle2">Reicht ({enough.length})</Typography>
                <ExpandMoreIcon sx={turned(showEnough)} />
              </ButtonBase>
              <Collapse in={showEnough} unmountOnExit>
                <Box sx={{ pt: 1 }}>{rows(enough)}</Box>
              </Collapse>
            </SectionCard>
          )}

          <Typography variant="caption" color="text.secondary">
            Gezählt: {needs.entries === 1 ? "1 geplantes Gericht" : `${needs.entries} geplante Gerichte`}
            {needs.entries_without_dish > 0 &&
              `, ohne ${needs.entries_without_dish === 1 ? "1 Eintrag" : `${needs.entries_without_dish} Einträge`} ohne Rezept`}
            . Der Vorrat zählt ganze Packungen, auch angebrochene.
          </Typography>
        </Box>
      )}

      {withCart && (
        <ActionBar>
          {held && (
            <Alert severity="warning" sx={{ mb: 1 }}>
              {held} {held === NEED_CHANGED && "Die Liste zeigt die neuen Mengen. "}In den Warenkorb gelegt wurde noch nichts.
            </Alert>
          )}
          {waitingForScans && (
            <Typography role="status" variant="body2" color="text.secondary" sx={{ mb: 1 }}>
              Ein Scan wird noch eingetragen, danach geht es von selbst weiter.
            </Typography>
          )}
          <Box sx={{ display: "flex", alignItems: "center", gap: 1.5 }}>
            <Box sx={{ flex: 1, minWidth: 0 }}>
              <Typography sx={{ fontWeight: 600 }} noWrap>
                {packs === 0 ? "Nichts gewählt" : packs === 1 ? "1 Packung" : `${packs} Packungen`}
              </Typography>
              <Typography variant="body2" color="text.secondary" noWrap>
                {total > 0 ? `etwa ${formatPrice(total)}` : "\u00a0"}
              </Typography>
            </Box>
            <Button
              variant="contained"
              size="large"
              startIcon={sending || filling ? <CircularProgress size={18} color="inherit" /> : <ShoppingCartIcon />}
              onClick={toCart}
              disabled={sending || changing || !upToDate || chosen.length === 0}
              sx={{ minHeight: 48, flexShrink: 0 }}
            >
              In den Warenkorb
            </Button>
          </Box>
        </ActionBar>
      )}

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
    </>
  );
};

export default NeedsPanel;
