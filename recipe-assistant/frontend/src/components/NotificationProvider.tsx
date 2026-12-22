import React, { createContext, useCallback, useContext, useMemo, useState } from "react";
import { Alert, Snackbar } from "@mui/material";

type Severity = "success" | "error" | "warning" | "info";

interface NotificationContextType {
  notify: (message: string, severity?: Severity) => void;
}

/** Longer messages than this are not read in the usual three seconds. */
const LONG_TEXT = 80;
const SHORT_MS = 3_000;
const LONG_MS = 10_000;

const NotificationContext = createContext<NotificationContextType>({
  notify: () => {},
});

export const useNotification = () => useContext(NotificationContext);

export const NotificationProvider: React.FC<{ children: React.ReactNode }> = ({
  children,
}) => {
  const [open, setOpen] = useState(false);
  const [count, setCount] = useState(0);
  const [message, setMessage] = useState("");
  const [severity, setSeverity] = useState<Severity>("info");

  const notify = useCallback((msg: string, sev: Severity = "info") => {
    setMessage(msg);
    setSeverity(sev);
    setCount((n) => n + 1);
    setOpen(true);
  }, []);

  const long = message.length > LONG_TEXT;

  // Stable value: showing/hiding the snackbar must not re-render every consumer.
  const value = useMemo(() => ({ notify }), [notify]);

  return (
    <NotificationContext.Provider value={value}>
      {children}
      <Snackbar
        // Each message has its whole time, also when it replaces another one.
        key={count}
        open={open}
        autoHideDuration={long ? LONG_MS : SHORT_MS}
        // A tap elsewhere must not take away what is still being read.
        onClose={(_, reason) => {
          if (reason !== "clickaway" || !long) setOpen(false);
        }}
        anchorOrigin={{ vertical: "bottom", horizontal: "center" }}
        // Above the navigation at the bottom of a phone (see AppShell), and
        // above the page's own buttons there (see ActionBar).
        sx={{
          bottom: {
            xs: "calc(var(--bottom-inset, 0px) + var(--action-bar, 0px) + 8px)",
            sm: "calc(var(--bottom-inset, 0px) + var(--action-bar, 0px) + 24px)",
          },
        }}
      >
        <Alert
          onClose={() => setOpen(false)}
          closeText="Schließen"
          severity={severity}
          slotProps={{ closeButton: { sx: { width: 44, height: 44, my: -0.75 } } }}
          sx={{ width: "100%" }}
        >
          {message}
        </Alert>
      </Snackbar>
    </NotificationContext.Provider>
  );
};
