import { useState } from "react";
import { Box, Button, CircularProgress, Typography } from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import PlaylistAddCheckIcon from "@mui/icons-material/PlaylistAddCheck";
import { reconcileTrackedProducts } from "../../../api/client";
import { fillCart, usePicnicCart } from "../../../hooks/usePicnicCart";
import { usePicnicPendingOrders } from "../../../hooks/usePicnicOrders";
import { useTrackedProducts } from "../../../hooks/useTrackedProducts";
import { cartCounts } from "../../../utils/cart";
import { errorText } from "../../../utils/format";
import { useConfirm } from "../../common/ConfirmProvider";
import EmptyState from "../../common/EmptyState";
import ErrorState from "../../common/ErrorState";
import LoadingState from "../../common/LoadingState";
import { useNotification } from "../../NotificationProvider";
import { useRegisterRefresh } from "../../RefreshProvider";
import NewRuleDialog, { type RuleSubject } from "./NewRuleDialog";
import SubscriptionCard from "./SubscriptionCard";
import TrackedProductForm from "../../tracked/TrackedProductForm";
import type { TrackedProduct, TrackedProductCreate, TrackedProductUpdate } from "../../../types";

/** The restock rules, and the form for all of them. */
export default function SubscriptionsTab() {
  const { items, loading, error, create, update, remove, refetch } = useTrackedProducts();
  const { notify } = useNotification();
  const confirm = useConfirm();
  const { cart, filling } = usePicnicCart();
  const { quantityMap: onOrder } = usePicnicPendingOrders();
  const inCart = cartCounts(cart);
  const [choosing, setChoosing] = useState(false);
  /** What the open form is for; kept while it fades out. */
  const [form, setForm] = useState<{ open: boolean; subject?: RuleSubject; existing?: TrackedProduct }>({ open: false });
  const [checking, setChecking] = useState(false);

  useRegisterRefresh(refetch);

  // Runs the same check the backend does every few hours.
  const handleCheckNow = async () => {
    setChecking(true);
    try {
      // Up to ten new barcodes are looked up first.
      const result = await fillCart(10 + items.length, reconcileTrackedProducts, (r) => r.added.length > 0);
      const parts = [
        result.added.length > 0 &&
          `In den Warenkorb gelegt: ${result.added.map((a) => `${a.quantity}× ${a.name}`).join(", ")}`,
        result.failed.length > 0 && `Picnic hat abgelehnt: ${result.failed.join(", ")}`,
        result.skipped.length > 0 &&
          `Noch nicht zugeordnet, später erneut: ${result.skipped.join(", ")}`,
      ].filter(Boolean);
      const severity = result.failed.length > 0 ? "error" : result.added.length > 0 ? "success" : "info";
      notify(parts.length > 0 ? parts.join(" · ") : "Alles aufgefüllt, nichts nachzulegen", severity);
      refetch();
    } catch (e) {
      notify(errorText(e, "Prüfung fehlgeschlagen"), "error");
    } finally {
      setChecking(false);
    }
  };

  const handleCreate = async (data: TrackedProductCreate) => {
    await create(data);
    notify("Nachkauf-Regel angelegt", "success");
  };

  const handleUpdate = async (barcode: string, data: TrackedProductUpdate) => {
    await update(barcode, data);
    notify("Nachkauf-Regel geändert", "success");
  };

  const handleDelete = async (item: TrackedProduct) => {
    const sure = await confirm({
      title: "Nachkauf-Regel löschen?",
      text: `„${item.picnic_name || item.name}“ wird dann nicht mehr von selbst in den Warenkorb gelegt.`,
      confirmLabel: "Löschen",
      danger: true,
    });
    if (!sure) return;
    try {
      await remove(item.barcode);
      notify("Nachkauf-Regel gelöscht", "success");
    } catch (e) {
      notify(errorText(e, "Die Nachkauf-Regel ließ sich nicht löschen."), "error");
    }
  };

  // Read again after a change: what is on screen stays meanwhile.
  if (loading && items.length === 0) return <LoadingState />;
  if (error) return <ErrorState message={error} onRetry={refetch} />;

  const { subject } = form;
  return (
    <>
      <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1, mb: 1 }}>
        <Button startIcon={<AddIcon />} variant="contained" onClick={() => setChoosing(true)} sx={{ minHeight: 44 }}>
          Neue Regel
        </Button>
        <Button
          startIcon={checking || filling ? <CircularProgress size={16} color="inherit" /> : <PlaylistAddCheckIcon />}
          variant="outlined"
          onClick={handleCheckNow}
          disabled={checking || filling || items.length === 0}
          sx={{ minHeight: 44 }}
        >
          Jetzt prüfen
        </Button>
      </Box>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
        Fällt der Vorrat unter die Mindestmenge, legt die App das Produkt von selbst in den Warenkorb. Bestellt wird damit nichts.
      </Typography>
      {items.length === 0 ? (
        <EmptyState title="Noch keine Nachkauf-Regeln" />
      ) : (
        items.map(item => (
          <SubscriptionCard
            key={item.barcode}
            item={item}
            inCart={inCart[item.picnic_id] ?? 0}
            onOrder={onOrder[item.picnic_id] ?? 0}
            onEdit={(existing) => setForm({ open: true, existing })}
            onDelete={handleDelete}
          />
        ))
      )}
      <NewRuleDialog
        open={choosing}
        rules={items}
        onClose={() => setChoosing(false)}
        onPick={(picked) => {
          setChoosing(false);
          setForm({ open: true, subject: picked });
        }}
      />
      <TrackedProductForm
        open={form.open}
        mode={form.existing ? "edit" : "create"}
        existing={form.existing}
        product={subject && "product" in subject ? subject.product : undefined}
        initialBarcode={subject && "barcode" in subject ? subject.barcode : undefined}
        initialName={subject && "barcode" in subject ? subject.name : undefined}
        onClose={() => setForm((now) => ({ ...now, open: false }))}
        onSubmitCreate={handleCreate}
        onSubmitUpdate={handleUpdate}
      />
    </>
  );
}
