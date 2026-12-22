import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import StorefrontIcon from "@mui/icons-material/Storefront";
import { usePicnicLogin, usePicnicStatus } from "../hooks/usePicnic";
import { forgetCart } from "../hooks/usePicnicCart";
import { forgetOrders } from "../hooks/usePicnicOrders";
import EmptyState from "../components/common/EmptyState";
import ErrorState from "../components/common/ErrorState";
import SectionCard from "../components/common/SectionCard";
import { useUnsavedChanges } from "../components/layout/LeaveGuard";
import PageBody from "../components/layout/PageBody";

export default function PicnicLoginPage() {
  const { phase, error, start, sendCode, verify, reset } = usePicnicLogin();
  const { status, failed, refetch } = usePicnicStatus();
  const [code, setCode] = useState("");
  const navigate = useNavigate();
  useUnsavedChanges(phase !== "idle" && phase !== "success", "Die Anmeldung bei Picnic ist noch nicht fertig.");

  // What failed without the login is asked again at once, not after the pause
  // that follows a failed load.
  useEffect(() => {
    if (phase !== "success") return;
    void forgetCart();
    void forgetOrders();
  }, [phase]);

  useEffect(() => {
    if (phase === "success") {
      refetch();
      const t = setTimeout(() => navigate("/einkauf/warenkorb", { replace: true }), 1500);
      return () => clearTimeout(t);
    }
  }, [phase, navigate, refetch]);

  const handleReset = () => {
    setCode("");
    reset();
  };

  const waiting =
    phase === "starting"
      ? "Anmeldung wird gestartet …"
      : phase === "sending_code"
        ? "Code wird gesendet …"
        : phase === "verifying"
          ? "Code wird geprüft …"
          : "";
  const signedIn = phase === "idle" && status?.enabled;
  const missing = phase === "idle" && status !== null && !failed && !status.enabled && !status.needs_login;

  return (
    <PageBody>
      <Box sx={{ maxWidth: 500, mx: "auto" }}>
        {missing ? (
          <EmptyState
            icon={<StorefrontIcon />}
            title="Picnic ist nicht eingerichtet"
            text="E-Mail-Adresse und Passwort des Picnic-Kontos gehören in die Optionen des Add-ons in Home Assistant."
          />
        ) : (
          <SectionCard title="Bei Picnic anmelden">
            {error && (
              <Box sx={{ mb: 2 }}>
                <ErrorState message={error} />
              </Box>
            )}

            {phase === "idle" && (
              <>
                {signedIn && (
                  <Alert severity="success" sx={{ mb: 2 }}>
                    Angemeldet{status.account?.email ? ` als ${status.account.email}` : ""}. Neu anmelden ist nur nötig,
                    wenn etwas nicht mehr geht.
                  </Alert>
                )}
                <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
                  Picnic schickt dir zur Anmeldung einen Code, per SMS oder E-Mail.
                </Typography>
                <Button variant={signedIn ? "outlined" : "contained"} onClick={start} fullWidth sx={{ minHeight: 48 }}>
                  {signedIn ? "Neu anmelden" : "Anmeldung starten"}
                </Button>
              </>
            )}

            {waiting && (
              <Box role="status" sx={{ display: "flex", alignItems: "center", gap: 1.5, minHeight: 48 }}>
                <CircularProgress size={24} />
                <Typography>{waiting}</Typography>
              </Box>
            )}

            {phase === "awaiting_2fa" && (
              <>
                <Typography sx={{ mb: 2 }}>Wohin soll der Code gehen?</Typography>
                <Stack direction="row" spacing={1.5}>
                  <Button variant="contained" onClick={() => sendCode("SMS")} sx={{ flex: 1, minHeight: 48 }}>
                    Per SMS
                  </Button>
                  <Button variant="outlined" onClick={() => sendCode("EMAIL")} sx={{ flex: 1, minHeight: 48 }}>
                    Per E-Mail
                  </Button>
                </Stack>
              </>
            )}

            {phase === "awaiting_code" && (
              <Box
                component="form"
                onSubmit={(e) => {
                  e.preventDefault();
                  if (code.trim()) void verify(code.trim());
                }}
              >
                <TextField
                  label="Code von Picnic"
                  value={code}
                  onChange={(e) => setCode(e.target.value)}
                  fullWidth
                  autoFocus
                  sx={{ mb: 2 }}
                  slotProps={{ htmlInput: { inputMode: "numeric", autoComplete: "one-time-code" } }}
                />
                <Stack direction="row" spacing={1.5}>
                  <Button type="submit" variant="contained" disabled={!code.trim()} sx={{ flex: 1, minHeight: 48 }}>
                    Anmelden
                  </Button>
                  <Button variant="outlined" onClick={handleReset} sx={{ flex: 1, minHeight: 48 }}>
                    Neuer Code
                  </Button>
                </Stack>
              </Box>
            )}

            {phase === "success" && <Alert severity="success">Angemeldet. Gleich geht es zum Warenkorb.</Alert>}
          </SectionCard>
        )}
      </Box>
    </PageBody>
  );
}
