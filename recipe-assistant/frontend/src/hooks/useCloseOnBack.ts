import { useEffect, useRef } from "react";

/** How to close each open dialog, the one on top last. */
const dialogs: (() => void)[] = [];

export const topDialog = (): (() => void) | undefined => dialogs[dialogs.length - 1];

/** While `open`, "back" (browser, phone) runs `close` instead of leaving the
 *  page: the function behind the dialog's X, which may ask first. LeaveGuard
 *  listens for it. */
export function useCloseOnBack(open: boolean, close: () => void): void {
  const latest = useRef(close);
  useEffect(() => {
    latest.current = close;
  });
  useEffect(() => {
    if (!open) return;
    const run = () => latest.current();
    dialogs.push(run);
    return () => {
      dialogs.splice(dialogs.indexOf(run), 1);
    };
  }, [open]);
}
