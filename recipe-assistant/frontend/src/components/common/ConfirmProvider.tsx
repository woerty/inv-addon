import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import {
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
} from "@mui/material";
import { useLocation } from "react-router-dom";
import { useCloseOnBack } from "../../hooks/useCloseOnBack";

export interface ConfirmOptions {
  title: string;
  text?: string;
  /** What the confirming button says, best a verb. */
  confirmLabel?: string;
  /** Something is lost: red button, and Enter alone does not confirm. */
  danger?: boolean;
}

type Confirm = (opts: ConfirmOptions) => Promise<boolean>;

const ConfirmContext = createContext<Confirm | null>(null);

/** `if (!(await confirm({ title: "…" }))) return;` -- in place of
 *  the browser's own question. False on "Abbrechen", Esc, "back" and a tap beside the dialog. */
export function useConfirm(): Confirm {
  const confirm = useContext(ConfirmContext);
  if (!confirm) throw new Error("useConfirm must be used within a ConfirmProvider");
  return confirm;
}

export const ConfirmProvider = ({ children }: { children: ReactNode }) => {
  // Kept while the dialog fades out, so its text doesn't vanish first.
  const [options, setOptions] = useState<ConfirmOptions>({ title: "" });
  const [open, setOpen] = useState(false);
  const answer = useRef<((confirmed: boolean) => void) | null>(null);

  const settle = useCallback((confirmed: boolean) => {
    setOpen(false);
    answer.current?.(confirmed);
    answer.current = null;
  }, []);

  // Stable: asking must not re-render every component that can ask.
  const confirm = useCallback<Confirm>(
    (opts) =>
      new Promise((resolve) => {
        settle(false); // a question still open is answered by the new one
        answer.current = resolve;
        setOptions(opts);
        setOpen(true);
      }),
    [settle]
  );

  useCloseOnBack(open, () => settle(false));

  // Leaving the page takes its question along.
  const { pathname } = useLocation();
  useEffect(() => settle(false), [pathname, settle]);

  const { title, text, confirmLabel = "Bestätigen", danger = false } = options;
  return (
    <ConfirmContext.Provider value={confirm}>
      {children}
      <Dialog open={open} onClose={() => settle(false)} role="alertdialog" fullWidth maxWidth="xs">
        <DialogTitle sx={{ overflowWrap: "anywhere" }}>{title}</DialogTitle>
        {text && (
          <DialogContent>
            <DialogContentText sx={{ overflowWrap: "anywhere" }}>{text}</DialogContentText>
          </DialogContent>
        )}
        <DialogActions>
          <Button autoFocus={danger} onClick={() => settle(false)} sx={{ minHeight: 44 }}>
            Abbrechen
          </Button>
          <Button
            autoFocus={!danger}
            variant="contained"
            color={danger ? "error" : "primary"}
            onClick={() => settle(true)}
            sx={{ minHeight: 44 }}
          >
            {confirmLabel}
          </Button>
        </DialogActions>
      </Dialog>
    </ConfirmContext.Provider>
  );
};
