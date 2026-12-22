import { Alert, Button } from "@mui/material";

type Props = {
  message: string;
  /** Offers "Erneut versuchen"; leave it out where trying again is the
   *  button that was just pressed. */
  onRetry?: () => void;
};

/** Something failed: the reason and, for a failed load, another try. */
const ErrorState = ({ message, onRetry }: Props) => (
  <Alert
    severity="error"
    // On a phone the button goes below a long reason instead of squeezing it.
    sx={{
      flexWrap: "wrap",
      "& .MuiAlert-message": { flex: "1 1 180px", overflowWrap: "anywhere" },
      "& .MuiAlert-action": { alignItems: "center", pt: 0, mr: 0 },
    }}
    action={
      onRetry && (
        <Button color="inherit" size="small" onClick={onRetry} sx={{ minHeight: 44 }}>
          Erneut versuchen
        </Button>
      )
    }
  >
    {message}
  </Alert>
);

export default ErrorState;
