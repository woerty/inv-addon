import { useEffect, useState } from "react";
import { Box, Button, MenuItem, TextField, ToggleButton, ToggleButtonGroup, Typography } from "@mui/material";
import QrCodeScannerIcon from "@mui/icons-material/QrCodeScanner";
import type { ImportCandidate, ImportDecision, TrackedProduct } from "../../types";
import { MatchCandidateList } from "./MatchCandidateList";
import PicnicImage from "../common/PicnicImage";
import { useUnsavedChanges } from "../layout/LeaveGuard";

interface Props {
  candidate: ImportCandidate;
  storageLocations: string[];
  /** The delivery is being booked in. */
  disabled: boolean;
  /** Called with the preselected decision right away, then with every change. */
  onChange: (decision: ImportDecision) => void;
  synthTracked?: TrackedProduct | null;
  onPromote?: (tracked: TrackedProduct) => void;
}

/** One delivered product: which article of the stock it is. */
export function ReviewCard({ candidate, storageLocations, disabled, onChange, synthTracked, onPromote }: Props) {
  const suggestions = candidate.match_suggestions;
  const confident = candidate.best_confidence >= 92;
  const initialAction = confident ? "match_existing" : "skip";
  const initialTarget = confident ? (suggestions[0]?.inventory_barcode ?? null) : null;

  const [action, setAction] = useState<ImportDecision["action"]>(initialAction);
  const [targetBarcode, setTargetBarcode] = useState<string | null>(initialTarget);
  const [pickedLocation, setPickedLocation] = useState<string | null>(null);
  // The locations may arrive after the card.
  const storageLocation = pickedLocation ?? storageLocations[0] ?? "";

  const changed = action !== initialAction || targetBarcode !== initialTarget || pickedLocation !== null;
  useUnsavedChanges(changed && !disabled, "Die Lieferung ist noch nicht eingebucht.");

  useEffect(() => {
    onChange({
      picnic_id: candidate.picnic_id,
      action,
      target_barcode: action === "match_existing" ? targetBarcode : null,
      storage_location: action === "create_new" ? storageLocation || null : null,
    });
    // Only a new decision counts; the parent's onChange is new on every render.
  }, [candidate.picnic_id, action, targetBarcode, storageLocation]);

  return (
    <Box sx={{ py: 1.5, borderTop: 1, borderColor: "divider" }}>
      <Box sx={{ display: "flex", alignItems: "center", gap: 1.5, mb: 1 }}>
        <PicnicImage imageId={candidate.picnic_image_id} size={40} />
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography variant="body2" sx={{ fontWeight: 600, overflowWrap: "anywhere" }}>
            {candidate.picnic_name}
          </Typography>
          <Typography variant="caption" color="text.secondary">
            {[`${candidate.ordered_quantity} ×`, candidate.picnic_unit_quantity].filter(Boolean).join(" ")}
          </Typography>
        </Box>
      </Box>

      <ToggleButtonGroup
        exclusive
        fullWidth
        size="small"
        color="primary"
        value={action}
        disabled={disabled}
        onChange={(_, next: ImportDecision["action"] | null) => next && setAction(next)}
        aria-label={`Was mit ${candidate.picnic_name} geschieht`}
        sx={{ "& .MuiToggleButton-root": { minHeight: 44, px: 0.5 } }}
      >
        <ToggleButton value="match_existing" disabled={disabled || suggestions.length === 0}>Zuordnen</ToggleButton>
        <ToggleButton value="create_new">Neu anlegen</ToggleButton>
        <ToggleButton value="skip">Überspringen</ToggleButton>
      </ToggleButtonGroup>

      {action === "match_existing" && (
        <Box sx={{ mt: 0.5 }}>
          <MatchCandidateList suggestions={suggestions} selectedBarcode={targetBarcode} onSelect={setTargetBarcode} />
        </Box>
      )}

      {action === "create_new" && storageLocations.length > 0 && (
        <TextField
          select
          fullWidth
          size="small"
          label="Lagerort"
          value={storageLocation}
          disabled={disabled}
          onChange={(e) => setPickedLocation(e.target.value)}
          sx={{ mt: 1.5, "& .MuiInputBase-root": { minHeight: 44 } }}
        >
          {storageLocations.map((loc) => (
            <MenuItem key={loc} value={loc} sx={{ minHeight: 44 }}>{loc}</MenuItem>
          ))}
        </TextField>
      )}

      {synthTracked && onPromote && (
        <Button
          startIcon={<QrCodeScannerIcon />}
          onClick={() => onPromote(synthTracked)}
          disabled={disabled}
          sx={{ minHeight: 44, mt: 0.5 }}
        >
          Barcode zur Nachkauf-Regel nachtragen
        </Button>
      )}
    </Box>
  );
}
