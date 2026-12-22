import { useEffect, useMemo, useState } from "react";
import { Box, Button, CircularProgress, Typography } from "@mui/material";
import { usePicnicImport } from "../../../hooks/usePicnic";
import { useTrackedProducts } from "../../../hooks/useTrackedProducts";
import { getStorageLocations } from "../../../api/client";
import { errorText, formatLongDay, isRefusal } from "../../../utils/format";
import EmptyState from "../../common/EmptyState";
import ErrorState from "../../common/ErrorState";
import LoadingState from "../../common/LoadingState";
import SectionCard from "../../common/SectionCard";
import { useConfirm } from "../../common/ConfirmProvider";
import { useNotification } from "../../NotificationProvider";
import { useRegisterRefresh } from "../../RefreshProvider";
import { ReviewCard } from "../ReviewCard";
import PromoteBarcodeDialog from "../PromoteBarcodeDialog";
import type { ImportAction, ImportDecision, ImportDelivery, TrackedProduct } from "../../../types";

/** What "Einbuchen" will do, and what is still missing for it. */
const summarize = (decisions: ImportDecision[]) => {
  const count = (action: ImportAction) => decisions.filter((d) => d.action === action).length;
  const open = decisions.filter((d) => d.action === "match_existing" && !d.target_barcode).length;
  return {
    ready: decisions.length > 0 && open === 0,
    text:
      open > 0
        ? `Noch ohne Zuordnung: ${open}`
        : `${count("match_existing")} zugeordnet · ${count("create_new")} neu · ${count("skip")} übersprungen`,
  };
};

export default function ImportSection() {
  const { data, loading, error, importing, fetchImport, commit } = usePicnicImport();
  const confirm = useConfirm();
  const { items: tracked, promote } = useTrackedProducts();
  const { notify } = useNotification();
  const [storageLocations, setStorageLocations] = useState<string[]>([]);
  const [decisions, setDecisions] = useState<Record<string, Record<string, ImportDecision>>>({});
  const [promoteTarget, setPromoteTarget] = useState<TrackedProduct | null>(null);
  const busy = importing !== null;

  // Not while a delivery is being booked in, also when that began before the
  // person left the page and came back: afterwards the list is another one.
  useEffect(() => {
    if (!busy) void fetchImport();
  }, [busy, fetchImport]);
  useRegisterRefresh(fetchImport);
  useEffect(() => {
    getStorageLocations().then((locs) => setStorageLocations(locs.map((l) => l.name))).catch(() => {});
  }, []);

  const synthTrackedMap = useMemo(() => {
    const map: Record<string, TrackedProduct> = {};
    for (const tp of tracked) {
      if (tp.barcode.startsWith("picnic:") && tp.picnic_id) {
        map[tp.picnic_id] = tp;
      }
    }
    return map;
  }, [tracked]);

  const handleDecision = (deliveryId: string, decision: ImportDecision) => {
    setDecisions(prev => ({
      ...prev,
      [deliveryId]: { ...prev[deliveryId], [decision.picnic_id]: decision },
    }));
  };

  const handlePromote = async (synthBarcode: string, newBarcode: string) => {
    const result = await promote(synthBarcode, newBarcode);
    notify(
      result.merged
        ? "Barcode übernommen (bestehende Regel ersetzt)"
        : "Barcode übernommen",
      "success"
    );
    return result;
  };

  const handleCommit = async ({ delivery_id, items }: ImportDelivery) => {
    const chosen = Object.values(decisions[delivery_id] ?? {});
    if (chosen.length === 0) return;
    const skipped = chosen
      .filter((d) => d.action === "skip")
      .map((d) => items.find((item) => item.picnic_id === d.picnic_id)?.picnic_name ?? d.picnic_id);
    if (skipped.length > 0) {
      const some = skipped.slice(0, 5).join(", ");
      const sure = await confirm({
        title: skipped.length === 1 ? "1 Artikel überspringen?" : `${skipped.length} Artikel überspringen?`,
        text:
          `${some}${skipped.length > 5 ? ` und ${skipped.length - 5} weitere` : ""}: kommt nicht in den Vorrat. ` +
          "Die Lieferung gilt danach als erledigt und lässt sich nicht noch einmal einbuchen.",
        confirmLabel: "Einbuchen",
        danger: true,
      });
      if (!sure) return;
    }
    try {
      const result = await commit(delivery_id, chosen);
      notify(
        `Eingebucht: ${result.imported} zugeordnet, ${result.created} neu, ${result.skipped} übersprungen`,
        "success"
      );
    } catch (e) {
      notify(
        isRefusal(e)
          ? errorText(e, "Die Lieferung ließ sich nicht einbuchen.")
          : "Ob die Lieferung eingebucht wurde, ist unklar. Steht sie hier nicht mehr, ist sie im Vorrat.",
        isRefusal(e) ? "error" : "warning"
      );
    }
  };

  if (loading) {
    return (
      <Box role="status">
        <LoadingState />
        {busy && (
          <Typography variant="body2" color="text.secondary" align="center">
            Die Lieferung wird gerade eingebucht …
          </Typography>
        )}
      </Box>
    );
  }
  if (error) return <ErrorState message={error} onRetry={fetchImport} />;
  if (!data || data.deliveries.length === 0) {
    return <EmptyState title="Alle Lieferungen sind eingebucht" />;
  }

  return (
    <Box sx={{ display: "grid", gridTemplateColumns: "minmax(0, 1fr)", gap: 2 }}>
      {data.deliveries.map(delivery => {
        const { ready, text } = summarize(Object.values(decisions[delivery.delivery_id] ?? {}));
        return (
          <SectionCard
            key={delivery.delivery_id}
            title={delivery.delivered_at ? formatLongDay(delivery.delivered_at) : "Lieferung"}
          >
            {delivery.items.map(candidate => (
              <ReviewCard
                key={candidate.picnic_id}
                candidate={candidate}
                storageLocations={storageLocations}
                disabled={busy}
                onChange={d => handleDecision(delivery.delivery_id, d)}
                synthTracked={synthTrackedMap[candidate.picnic_id] ?? null}
                onPromote={setPromoteTarget}
              />
            ))}
            <Typography variant="body2" color="text.secondary" sx={{ pt: 1.5, borderTop: 1, borderColor: "divider" }}>
              {text}
            </Typography>
            <Button
              variant="contained"
              fullWidth
              onClick={() => handleCommit(delivery)}
              disabled={!ready || busy}
              startIcon={importing === delivery.delivery_id && <CircularProgress size={18} color="inherit" />}
              sx={{ mt: 1, minHeight: 48 }}
            >
              {importing === delivery.delivery_id ? "Wird eingebucht …" : "Einbuchen"}
            </Button>
          </SectionCard>
        );
      })}
      <PromoteBarcodeDialog
        tracked={promoteTarget}
        onClose={() => setPromoteTarget(null)}
        onPromote={handlePromote}
      />
    </Box>
  );
}
