import { useEffect, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  Typography,
} from "@mui/material";
import CalendarMonthIcon from "@mui/icons-material/CalendarMonth";
import DeleteSweepIcon from "@mui/icons-material/DeleteSweep";
import ShoppingCartIcon from "@mui/icons-material/ShoppingCart";
import { Link } from "react-router-dom";
import CartItemComponent from "./CartItem";
import SlotPicker from "./SlotPicker";
import { isCartChanged, placeOrder, refusedOrder, unclearOrder, useOrdering } from "../../../hooks/checkout";
import { readSlots, useDeliverySlots } from "../../../hooks/useDeliverySlots";
import { cartRevision, cartToOrder } from "../../../hooks/usePicnicCart";
import type { Cart, DeliverySlot } from "../../../types";
import { cartCents, cartCounts, undeliverableItems } from "../../../utils/cart";
import { errorText, formatDayMonth, formatNearDay, formatPrice, formatTime, formatWeekday } from "../../../utils/format";
import ActionBar from "../../common/ActionBar";
import { useConfirm } from "../../common/ConfirmProvider";
import EmptyState from "../../common/EmptyState";
import ErrorState from "../../common/ErrorState";
import LoadingState from "../../common/LoadingState";
import { useNotification } from "../../NotificationProvider";

const slotText = (slot: DeliverySlot) =>
  `${formatWeekday(slot.window_start)}, ${formatDayMonth(slot.window_start)}, ` +
  `${formatTime(slot.window_start)} – ${formatTime(slot.window_end)}`;

const belowMinimum = (cents: number, slot: DeliverySlot | undefined) =>
  slot?.minimum_order_value_cents != null && cents < slot.minimum_order_value_cents;

/** What an order is about, as the person sees it. */
interface Offer {
  /** picnic_id -> name and count */
  items: Record<string, { name: string; count: number }>;
  articles: number;
  cents: number;
  slot?: DeliverySlot;
}

const offerOf = (cart: Cart, slot: DeliverySlot | undefined): Offer => {
  const counts = cartCounts(cart);
  return {
    items: Object.fromEntries(
      cart.items.map(({ picnic_id, name }) => [picnic_id, { name, count: counts[picnic_id] ?? 0 }])
    ),
    articles: cart.total_items,
    cents: cartCents(cart),
    slot,
  };
};

/** Which articles are not as they were: "Vollmilch: 3 statt 2". */
const changedItems = (before: Offer, now: Offer): string[] =>
  [...new Set([...Object.keys(before.items), ...Object.keys(now.items)])].flatMap((id) => {
    const [old, current] = [before.items[id], now.items[id]];
    return old?.count === current?.count
      ? []
      : [`${(current ?? old)?.name}: ${current?.count ?? 0} statt ${old?.count ?? 0}`];
  });

interface CartTabProps {
  cart: Cart | null;
  loading: boolean;
  /** The cart could not be loaded. */
  loadError: string | null;
  /** Changes are on their way: the cart shown is not the one it will be. */
  changing: boolean;
  /** The backend is putting something into it. */
  filling: boolean;
  /** Another one: the cart changed or may have (see `cartRevision`). */
  revision: number;
  onReload: () => void;
  onAdd: (picnicId: string, count: number) => Promise<void>;
  onRemove: (picnicId: string, count: number) => Promise<void>;
  onClear: () => Promise<void>;
  onProductClick: (picnicId: string) => void;
  onOrderPlaced?: () => void;
}

export default function CartTab({
  cart, loading, loadError, changing, filling, revision, onReload, onAdd, onRemove, onClear, onProductClick, onOrderPlaced,
}: CartTabProps) {
  const { notify } = useNotification();
  const confirm = useConfirm();
  const hasItems = !!cart && cart.items.length > 0;
  const {
    slots, selectedSlotId, loading: slotsLoading, settling, error: slotsError, refetch: refetchSlots, select,
  } = useDeliverySlots(hasItems);

  // The order dialog. It opens at once and reads cart and delivery times anew
  // before it asks: those on screen may be a few minutes old. What it asks
  // about stays as it is, whatever the page behind it reads meanwhile, and is
  // what gets ordered: the backend refuses anything else. When the cart may
  // have changed since, it checks and asks again.
  const [orderOpen, setOrderOpen] = useState(false);
  const [step, setStep] = useState<"checking" | "asking" | "placing">("checking");
  /** What it asks about, and the cart's revision then. */
  const [offer, setOffer] = useState<(Offer & { revision: number }) | null>(null);
  /** What the person saw before, on the page or in the dialog. */
  const [seen, setSeen] = useState<Offer>({ items: {}, articles: 0, cents: 0 });
  /** Why the dialog asks again. */
  const [again, setAgain] = useState("");
  /** Picnic's reason for a clear no. */
  const [refusal, setRefusal] = useState<string | null>(null);
  const asked = useRef(0); // counts up when a question starts or is given up
  const here = useRef(true); // false once the page was left
  useEffect(() => {
    here.current = true;
    return () => {
      here.current = false;
    };
  }, []);

  const [choosingSlot, setChoosingSlot] = useState(false);
  /** Nobody knows whether the last order arrived: no second one before the
   *  person has looked (see OrderWarning). */
  const unclear = unclearOrder.use();

  const outdated = orderOpen && step === "asking" && !refusal && offer?.revision !== revision;
  useEffect(() => {
    if (outdated && offer) void askOrder(offer);
  }, [outdated]);

  const placing = orderOpen && step === "placing";
  const ordering = useOrdering();
  const underWay =
    ordering && !placing
      ? "Deine Bestellung wird gerade aufgegeben. Änderungen warten so lange."
      : filling
        ? "Der Warenkorb wird gerade gefüllt. Änderungen und Bestellen warten so lange."
        : "";

  const selectedSlot = slots.find(s => s.slot_id === selectedSlotId);
  const mov = selectedSlot?.minimum_order_value_cents ?? null;

  const handleClear = async () => {
    const sure = await confirm({
      title: "Warenkorb leeren?",
      text: `Alle ${cart?.total_items} Artikel werden aus dem Picnic-Warenkorb entfernt.`,
      confirmLabel: "Leeren",
      danger: true,
    });
    if (!sure) return;
    try {
      await onClear();
    } catch (e) {
      notify(errorText(e, "Der Warenkorb ließ sich nicht leeren."), "error");
    }
  };

  const handleSelectSlot = async (slotId: string) => {
    try {
      await select(slotId);
      setChoosingSlot(false);
    } catch (e) {
      notify(errorText(e, "Das Lieferfenster ließ sich nicht wählen."), "error");
    }
  };

  const closeOrder = () => {
    asked.current += 1;
    setOrderOpen(false);
  };

  /** `before`: what the person has seen so far; `reason`: why it asks again. */
  const askOrder = async (before: Offer, reason = "") => {
    const question = ++asked.current;
    const wasOpen = orderOpen;
    setSeen(before);
    setAgain(reason);
    setRefusal(null);
    setStep("checking");
    setOrderOpen(true);
    const [[now, readAt], times] = await Promise.all([
      cartToOrder().then((read) => [read, cartRevision()] as const),
      readSlots(),
    ]);
    if (question !== asked.current) return;
    const slot = times?.slots.find(s => s.slot_id === times.selected_slot_id);
    const deliverable = now && now.items.length > 0 && undeliverableItems(now).length === 0;
    if (deliverable && slot && !belowMinimum(cartCents(now), slot)) {
      setOffer({ ...offerOf(now, slot), revision: readAt });
      setStep("asking");
    } else {
      // Could not be read, emptied, below the minimum, something in it that
      // cannot be delivered: the page says so.
      closeOrder();
      if (wasOpen) notify(reason || "Noch nichts bestellt: Bitte den Warenkorb noch einmal ansehen.", "warning");
    }
  };

  const handlePlaceOrder = async () => {
    if (!offer?.slot) return;
    setStep("placing");
    try {
      const outcome = await placeOrder({
        expected_items: Object.fromEntries(Object.entries(offer.items).map(([id, { count }]) => [id, count])),
        expected_count: offer.articles,
        expected_total_cents: offer.cents,
        expected_slot_id: offer.slot.slot_id,
      });
      if (outcome === "under way") return; // a second tap
      closeOrder();
      if (outcome === "unclear") return; // the app warns, see OrderWarning
      // Said by the app, not by this tab: the page moves on to the orders.
      notify("Bestellung aufgegeben!", "success");
      if (here.current) onOrderPlaced?.();
    } catch (e) {
      const reason = errorText(e, "Bestellung fehlgeschlagen");
      if (!here.current) {
        refusedOrder.set(() => reason);
      } else if (isCartChanged(e)) {
        void askOrder(offer, reason);
      } else {
        // Trying again starts with "Jetzt bestellen", so with a fresh cart.
        setRefusal(reason);
        setStep("asking");
      }
    }
  };

  const waiting = underWay && (
    <Box role="status" sx={{ display: "flex", alignItems: "center", gap: 1.5, mb: 1 }}>
      <CircularProgress size={18} />
      <Typography variant="body2">{underWay}</Typography>
    </Box>
  );

  const gone = cart ? undeliverableItems(cart).length : 0;
  const cents = cart ? cartCents(cart) : 0;
  const tooLittle = belowMinimum(cents, selectedSlot);
  /** What has to happen before it can be ordered. */
  const missing =
    gone > 0
      ? `${gone === 1 ? "1 Artikel ist" : `${gone} Artikel sind`} nicht lieferbar. Erst entfernen oder ein anderes Lieferfenster wählen.`
      : tooLittle && mov !== null
        ? `Noch ${formatPrice(mov - cents)} bis zum Mindestbestellwert von ${formatPrice(mov)}.`
        : !selectedSlot && !slotsLoading
          ? slotsError
            ? "Die Lieferfenster ließen sich nicht laden."
            : "Es fehlt noch ein Lieferfenster."
          : "";

  const page = !cart || cart.items.length === 0 ? (
    <>
      {waiting}
      {loading ? (
        <LoadingState />
      ) : loadError ? (
        <ErrorState message={loadError} onRetry={onReload} />
      ) : (
        <EmptyState
          icon={<ShoppingCartIcon />}
          title="Der Warenkorb ist leer"
          action={
            <Button variant="outlined" component={Link} to="/einkauf" sx={{ minHeight: 44 }}>
              Zum Bedarf
            </Button>
          }
        />
      )}
    </>
  ) : (
    <>
      <Box sx={{ mt: -1, mb: 2 }}>
        {cart.items.map(item => (
          <CartItemComponent
            key={item.picnic_id}
            item={item}
            locked={ordering}
            onAdd={onAdd}
            onRemove={onRemove}
            onClick={onProductClick}
          />
        ))}
        <Button
          color="error"
          startIcon={<DeleteSweepIcon />}
          onClick={handleClear}
          disabled={changing || ordering}
          sx={{ mt: 1, minHeight: 44 }}
        >
          Warenkorb leeren
        </Button>
      </Box>

      <ActionBar>
        {waiting ||
          (missing && (
            <Typography variant="body2" color="warning.main" sx={{ mb: 1 }}>
              {missing}
            </Typography>
          ))}
        <Box sx={{ display: "flex", alignItems: "center", gap: 1, mb: 1 }}>
          <Typography sx={{ flex: 1, minWidth: 0 }} noWrap>
            <Box component="span" sx={{ fontWeight: 700, fontSize: "1.25rem", mr: 1 }}>{formatPrice(cents)}</Box>
            <Box component="span" sx={{ color: "text.secondary", fontSize: "0.875rem" }}>{cart.total_items} Artikel</Box>
          </Typography>
          <Button
            variant="outlined"
            startIcon={slotsLoading || settling ? <CircularProgress size={16} color="inherit" /> : <CalendarMonthIcon />}
            onClick={() => setChoosingSlot(true)}
            disabled={ordering}
            aria-label={selectedSlot ? `Lieferfenster ${slotText(selectedSlot)}, ändern` : "Lieferfenster wählen"}
            sx={{ minHeight: 44, flexShrink: 0 }}
          >
            {selectedSlot
              ? `${formatNearDay(selectedSlot.window_start)}, ${formatTime(selectedSlot.window_start)}`
              : "Lieferfenster"}
          </Button>
        </Box>
        {unclear ? (
          <Typography variant="body2" color="warning.main" sx={{ minHeight: 48 }}>
            Die letzte Bestellung kann angekommen sein. Bestellen geht wieder, wenn du oben „Nachgesehen“ antippst.
          </Typography>
        ) : (
          <Button
            variant="contained"
            fullWidth
            size="large"
            disabled={!selectedSlot || tooLittle || gone > 0 || changing || settling || orderOpen || ordering}
            onClick={() => askOrder(offerOf(cart, selectedSlot))}
            sx={{ minHeight: 48 }}
          >
            Jetzt bestellen
          </Button>
        )}
      </ActionBar>
    </>
  );

  const differences = offer ? changedItems(seen, offer) : [];
  const cartDiffers = differences.length > 0 || offer?.cents !== seen.cents;
  const slotDiffers = offer?.slot?.slot_id !== seen.slot?.slot_id;

  return (
    <>
      {page}
      <SlotPicker
        open={choosingSlot && hasItems}
        onClose={() => setChoosingSlot(false)}
        slots={slots}
        selectedSlotId={selectedSlotId}
        loading={slotsLoading}
        error={slotsError}
        onRetry={refetchSlots}
        disabled={settling || ordering}
        onSelect={handleSelectSlot}
      />
      {/* Beside the page, whatever that shows: an order's outcome must not vanish with the cart. */}
      <Dialog open={orderOpen} onClose={() => !placing && closeOrder()} fullWidth maxWidth="xs">
        <DialogTitle>{refusal ? "Nicht bestellt" : "Verbindlich bestellen?"}</DialogTitle>
        <DialogContent>
          {refusal ? (
            <ErrorState message={refusal} />
          ) : step === "checking" || outdated || !offer ? (
            <Box sx={{ display: "flex", alignItems: "center", gap: 1.5 }}>
              <CircularProgress size={20} />
              <DialogContentText>Der Warenkorb wird noch einmal gelesen …</DialogContentText>
            </Box>
          ) : (
            <>
              {(again || cartDiffers || slotDiffers) && (
                <Alert severity="warning" sx={{ mb: 2 }}>
                  {again || (cartDiffers ? "Der Warenkorb hat sich geändert." : "Das Lieferfenster hat sich geändert.")}
                  {cartDiffers && ` Eben waren es noch ${seen.articles} Artikel für ${formatPrice(seen.cents)}.`}
                  {differences.slice(0, 4).map((line) => (
                    <Box key={line}>{line}</Box>
                  ))}
                  {differences.length > 4 && <Box>und {differences.length - 4} weitere</Box>}
                  {slotDiffers && seen.slot && ` Die Lieferung war eben noch ${slotText(seen.slot)}.`}
                </Alert>
              )}
              <DialogContentText>
                {offer.articles} Artikel für {formatPrice(offer.cents)} verbindlich bei Picnic
                bestellen? Diese Aktion kann nicht rückgängig gemacht werden.
              </DialogContentText>
              {offer.slot && (
                <DialogContentText color="text.primary" sx={{ mt: 1.5 }}>
                  Lieferung: {slotText(offer.slot)}
                </DialogContentText>
              )}
            </>
          )}
        </DialogContent>
        <DialogActions>
          <Button onClick={closeOrder} disabled={placing} sx={{ minHeight: 44 }}>
            {refusal ? "Schließen" : "Abbrechen"}
          </Button>
          {!refusal && (
            <Button
              onClick={handlePlaceOrder}
              variant="contained"
              disabled={!orderOpen || step !== "asking" || outdated || changing}
              sx={{ minHeight: 44 }}
            >
              {placing ? <CircularProgress size={20} /> : "Bestellen"}
            </Button>
          )}
        </DialogActions>
      </Dialog>
    </>
  );
}
