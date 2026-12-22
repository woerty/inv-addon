import { useEffect, useRef } from "react";
import { Alert, Box, Button } from "@mui/material";
import { refusedOrder, unclearOrder } from "../../hooks/checkout";

const Warning = ({ text, done, onClose }: { text: string; done: string; onClose: () => void }) => {
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    // The order button is at the end of a long page.
    box.current?.scrollIntoView({ block: "center" });
  }, []);
  return (
    <Box ref={box} sx={{ px: { xs: 2, md: 3 }, pt: { xs: 2, md: 3 } }}>
      <Alert
        severity="warning"
        variant="outlined"
        sx={{
          flexWrap: "wrap",
          "& .MuiAlert-message": { flex: "1 1 200px" },
          "& .MuiAlert-action": { pt: 0, alignItems: "center" },
        }}
        action={
          <Button color="inherit" onClick={onClose} sx={{ minHeight: 44 }}>
            {done}
          </Button>
        }
      >
        {text}
      </Alert>
    </Box>
  );
};

/** What must not be missed about an order: on every page, until it is closed. */
const OrderWarning = () => {
  const unclear = unclearOrder.use();
  const refused = refusedOrder.use();
  return (
    <>
      {unclear && (
        <Warning
          text="Picnic hat die Bestellung nicht bestätigt. Sie kann trotzdem angekommen sein. Bitte in der Picnic-App nachsehen, bevor du noch einmal bestellst."
          done="Nachgesehen"
          onClose={() => unclearOrder.set(() => false)}
        />
      )}
      {refused && <Warning text={`Nicht bestellt: ${refused}`} done="Schließen" onClose={() => refusedOrder.set(() => null)} />}
    </>
  );
};

export default OrderWarning;
