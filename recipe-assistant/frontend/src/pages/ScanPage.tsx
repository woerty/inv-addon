import { useEffect, useState } from "react";
import {
  Button,
  FormControl,
  FormControlLabel,
  FormLabel,
  MenuItem,
  Paper,
  Radio,
  RadioGroup,
  Select,
  TextField,
  Typography,
} from "@mui/material";
import { alpha } from "@mui/material/styles";
import { useZxing } from "react-zxing";
import { mayFillCart } from "../hooks/usePicnicCart";
import { useScanner, useCameraSwitch } from "../hooks/useScanner";
import PageBody from "../components/layout/PageBody";
import { useNotification } from "../components/NotificationProvider";
import { addItemByBarcode, removeItemByBarcode, getStorageLocations, createStorageLocation } from "../api/client";
import type { StorageLocation } from "../types";
import { errorText } from "../utils/format";
import CameraswitchIcon from "@mui/icons-material/Cameraswitch";
import { IconButton } from "@mui/material";

const ScanPage = () => {
  const { notify } = useNotification();
  const [mode, setMode] = useState<"add" | "remove">("add");
  const [manualBarcode, setManualBarcode] = useState("");
  const [sending, setSending] = useState(false);
  const [locations, setLocations] = useState<StorageLocation[]>([]);
  const [selectedLocation, setSelectedLocation] = useState("");
  const [newLocation, setNewLocation] = useState("");
  const [expirationDate, setExpirationDate] = useState("");

  useEffect(() => {
    getStorageLocations().then(setLocations).catch(() => {});
  }, []);

  /** Answers whether it went well. */
  const processBarcode = async (barcode: string): Promise<boolean> => {
    try {
      if (mode === "add") {
        const location = newLocation.trim() || selectedLocation;
        if (newLocation.trim()) {
          await createStorageLocation(newLocation.trim());
          const updated = await getStorageLocations();
          setLocations(updated);
          setNewLocation("");
        }
        const result = await addItemByBarcode(barcode, location, expirationDate || undefined);
        notify(result.message, "success");
      } else {
        const result = await mayFillCart(removeItemByBarcode(barcode));
        notify(result.message, "success");
      }
      return true;
    } catch (e) {
      notify(errorText(e), "error");
      return false;
    }
  };

  const { lastScanned, handleDecode } = useScanner({ onScan: processBarcode });
  const { facingMode, toggle: toggleCamera } = useCameraSwitch();
  const { ref } = useZxing({
    onDecodeResult: (result) => handleDecode(result.getText()),
    constraints: { video: { facingMode } },
  });

  const handleManualSubmit = async (e: React.SyntheticEvent) => {
    e.preventDefault();
    if (sending || !manualBarcode.trim()) return;
    setSending(true);
    if (await processBarcode(manualBarcode.trim())) {
      // Unless the next one is being typed already.
      setManualBarcode((now) => (now === manualBarcode ? "" : now));
    }
    setSending(false);
  };

  return (
    <PageBody>
      <FormControl component="fieldset" sx={{ mb: 2 }}>
        <FormLabel>Modus</FormLabel>
        <RadioGroup row value={mode} onChange={(e) => setMode(e.target.value as "add" | "remove")}>
          <FormControlLabel value="add" control={<Radio />} label="Hinzufügen" />
          <FormControlLabel value="remove" control={<Radio />} label="Entfernen" />
        </RadioGroup>
      </FormControl>

      <Paper variant="outlined" sx={{ position: "relative", overflow: "hidden", borderRadius: 2, mb: 1 }}>
        <video ref={ref} style={{ width: "100%", maxHeight: 300, display: "block" }} />
        <IconButton
          aria-label="Kamera wechseln"
          onClick={toggleCamera}
          sx={{
            position: "absolute",
            top: 8,
            right: 8,
            bgcolor: (theme) => alpha(theme.palette.common.black, 0.5),
            color: "common.white",
            "&:hover": { bgcolor: (theme) => alpha(theme.palette.common.black, 0.7) },
          }}
        >
          <CameraswitchIcon />
        </IconButton>
      </Paper>

      {lastScanned && (
        <Paper
          sx={{
            mt: 1,
            mb: 1,
            p: 1.5,
            bgcolor: (theme) => alpha(theme.palette.success.main, 0.18),
            textAlign: "center",
          }}
        >
          <Typography variant="body1" fontWeight="bold">
            Gescannt: {lastScanned}
          </Typography>
        </Paper>
      )}

      <form onSubmit={handleManualSubmit}>
        <TextField
          label="Barcode manuell eingeben"
          variant="outlined"
          fullWidth
          margin="normal"
          value={manualBarcode}
          onChange={(e) => setManualBarcode(e.target.value)}
        />

        {mode === "add" && (
          <>
            <Select
              value={selectedLocation}
              onChange={(e) => setSelectedLocation(e.target.value)}
              displayEmpty
              fullWidth
              sx={{ mb: 2 }}
            >
              <MenuItem value="">Lagerort auswählen...</MenuItem>
              {locations.map((loc) => (
                <MenuItem key={loc.id} value={loc.name}>
                  {loc.name}
                </MenuItem>
              ))}
            </Select>

            <TextField
              label="Neuer Lagerplatz (optional)"
              variant="outlined"
              fullWidth
              margin="normal"
              value={newLocation}
              onChange={(e) => setNewLocation(e.target.value)}
            />

            <TextField
              label="Ablaufdatum (optional)"
              type="date"
              fullWidth
              margin="normal"
              slotProps={{ inputLabel: { shrink: true } }}
              value={expirationDate}
              onChange={(e) => setExpirationDate(e.target.value)}
            />
          </>
        )}

        <Button
          type="submit"
          variant="contained"
          disabled={sending}
          color={mode === "add" ? "primary" : "secondary"}
          fullWidth
          sx={{ mt: 1 }}
        >
          {mode === "add" ? "Hinzufügen" : "Entfernen"}
        </Button>
      </form>
    </PageBody>
  );
};

export default ScanPage;
