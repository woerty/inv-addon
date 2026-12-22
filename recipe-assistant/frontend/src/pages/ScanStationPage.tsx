import { useState } from "react";
import { Box, Button, Paper, Typography } from "@mui/material";
import { IconButton } from "@mui/material";
import CameraswitchIcon from "@mui/icons-material/Cameraswitch";
import { useZxing } from "react-zxing";
import { useNavigate } from "react-router-dom";
import { useScanner, useCameraSwitch } from "../hooks/useScanner";
import { addItemByBarcode, removeItemByBarcode } from "../api/client";
import { mayFillCart } from "../hooks/usePicnicCart";
import { scanStationColors as colors } from "../theme";
import { errorText } from "../utils/format";

type Mode = "add" | "remove";

interface FeedbackState {
  message: string;
  type: "success" | "error";
}

const ScanStationPage = () => {
  const navigate = useNavigate();
  const [mode, setMode] = useState<Mode>("remove");
  const [feedback, setFeedback] = useState<FeedbackState | null>(null);

  const processBarcode = async (barcode: string) => {
    try {
      const result =
        mode === "add"
          ? await addItemByBarcode(barcode)
          : await mayFillCart(removeItemByBarcode(barcode));
      setFeedback({ message: result.message, type: "success" });
    } catch (e) {
      setFeedback({
        message: errorText(e),
        type: "error",
      });
    }
  };

  const { handleDecode } = useScanner({ onScan: processBarcode, cooldownMs: 2000 });
  const { facingMode, toggle: toggleCamera } = useCameraSwitch();
  const { ref } = useZxing({
    onDecodeResult: (result) => handleDecode(result.getText()),
    constraints: { video: { facingMode } },
  });

  return (
    <Box
      sx={{
        height: "100vh",
        display: "flex",
        flexDirection: "column",
        bgcolor: colors.background,
        color: "white",
      }}
    >
      {/* Header */}
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          px: 2,
          py: 1,
          bgcolor: colors.header,
        }}
      >
        <Button
          variant="text"
          sx={{ color: "white", fontSize: "1.2rem" }}
          onClick={() => navigate("/")}
        >
          &larr; Menü
        </Button>
        <Typography variant="h5" fontWeight="bold">
          Scan-Station
        </Typography>
        <Box sx={{ width: 80 }} />
      </Box>

      {/* Feedback - above camera so it's visible with keyboard open */}
      <Paper
        sx={{
          mx: 2,
          mt: 1,
          p: 1.5,
          textAlign: "center",
          bgcolor: feedback
            ? feedback.type === "success"
              ? colors.add.dark
              : colors.remove.dark
            : colors.idle,
          color: "white",
          borderRadius: 2,
        }}
      >
        <Typography variant="h6" fontWeight="bold">
          {feedback?.message ?? "Bereit zum Scannen..."}
        </Typography>
      </Paper>

      {/* Camera */}
      <Box sx={{ flex: 1, display: "flex", alignItems: "center", justifyContent: "center", p: 2, position: "relative" }}>
        <video
          ref={ref}
          style={{
            width: "100%",
            maxHeight: "100%",
            borderRadius: 12,
            objectFit: "cover",
          }}
        />
        <IconButton
          onClick={toggleCamera}
          sx={{
            position: "absolute",
            top: 16,
            right: 16,
            bgcolor: colors.cameraButton,
            color: "white",
            "&:hover": { bgcolor: colors.cameraButtonHover },
          }}
        >
          <CameraswitchIcon fontSize="large" />
        </IconButton>
      </Box>

      {/* Mode Toggle */}
      <Box sx={{ display: "flex", gap: 1, px: 2, pb: 1 }}>
        <Button
          fullWidth
          variant={mode === "add" ? "contained" : "outlined"}
          onClick={() => setMode("add")}
          sx={{
            py: 2,
            fontSize: "1.3rem",
            fontWeight: "bold",
            bgcolor: mode === "add" ? colors.add.main : "transparent",
            borderColor: colors.add.main,
            color: mode === "add" ? "white" : colors.add.main,
            "&:hover": { bgcolor: mode === "add" ? colors.add.dark : colors.add.faint },
          }}
        >
          EINTRAGEN
        </Button>
        <Button
          fullWidth
          variant={mode === "remove" ? "contained" : "outlined"}
          onClick={() => setMode("remove")}
          sx={{
            py: 2,
            fontSize: "1.3rem",
            fontWeight: "bold",
            bgcolor: mode === "remove" ? colors.remove.main : "transparent",
            borderColor: colors.remove.main,
            color: mode === "remove" ? "white" : colors.remove.main,
            "&:hover": { bgcolor: mode === "remove" ? colors.remove.dark : colors.remove.faint },
          }}
        >
          AUSTRAGEN
        </Button>
      </Box>

    </Box>
  );
};

export default ScanStationPage;
