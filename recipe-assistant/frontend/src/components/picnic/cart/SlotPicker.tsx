import {
  Box,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  Radio,
  RadioGroup,
  Typography,
} from "@mui/material";
import type { DeliverySlot } from "../../../types";
import { formatDayMonth, formatTime, formatWeekday } from "../../../utils/format";
import EmptyState from "../../common/EmptyState";
import ErrorState from "../../common/ErrorState";
import LoadingState from "../../common/LoadingState";

interface SlotPickerProps {
  open: boolean;
  onClose: () => void;
  slots: DeliverySlot[];
  selectedSlotId: string | null;
  loading: boolean;
  error: string | null;
  onRetry: () => void;
  disabled?: boolean;
  onSelect: (slotId: string) => void;
}

/** The delivery times to choose from, by day. */
export default function SlotPicker({
  open, onClose, slots, selectedSlotId, loading, error, onRetry, disabled, onSelect,
}: SlotPickerProps) {
  // Group consecutive slots by day; the list arrives already sorted by start time.
  const groups: { day: string; slots: DeliverySlot[] }[] = [];
  for (const slot of slots) {
    const day = `${formatWeekday(slot.window_start)}, ${formatDayMonth(slot.window_start)}`;
    let group = groups.find(g => g.day === day);
    if (!group) {
      group = { day, slots: [] };
      groups.push(group);
    }
    group.slots.push(slot);
  }

  return (
    <Dialog open={open} onClose={onClose} fullWidth maxWidth="xs">
      <DialogTitle>Lieferfenster</DialogTitle>
      <DialogContent>
        {loading ? (
          <LoadingState />
        ) : error ? (
          <ErrorState message={error} onRetry={onRetry} />
        ) : slots.length === 0 ? (
          <EmptyState title="Keine Lieferfenster frei" />
        ) : (
          <RadioGroup value={selectedSlotId ?? ""} onChange={e => onSelect(e.target.value)}>
            {groups.map(group => (
              <Box key={group.day} sx={{ mb: 1.5 }}>
                <Typography variant="subtitle2" color="text.secondary">{group.day}</Typography>
                {group.slots.map(slot => (
                  <FormControlLabel
                    key={slot.slot_id}
                    value={slot.slot_id}
                    control={<Radio />}
                    disabled={disabled || !slot.is_available}
                    label={`${formatTime(slot.window_start)}–${formatTime(slot.window_end)} Uhr${slot.is_available ? "" : " (ausgebucht)"}`}
                    sx={{ display: "flex", minHeight: 44 }}
                  />
                ))}
              </Box>
            ))}
          </RadioGroup>
        )}
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} sx={{ minHeight: 44 }}>Schließen</Button>
      </DialogActions>
    </Dialog>
  );
}
