import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  type MouseEvent,
  type ReactNode,
} from "react";
import { createPath, Link, useLocation, useNavigate, useResolvedPath, type LinkProps } from "react-router-dom";
import { topDialog } from "../../hooks/useCloseOnBack";
import { useConfirm } from "../common/ConfirmProvider";

interface LeaveGuard {
  /** Something is not saved yet; returns the function that takes it back. */
  hold: (text: string) => () => void;
  /** The text of something unsaved, if there is any. */
  held: () => string | undefined;
}

const LeaveGuardContext = createContext<LeaveGuard>({ hold: () => () => {}, held: () => undefined });

/** The navigation is always one tap away, also from a half filled form. Pages
 *  say here what would be lost, and the navigation asks before it leaves. */
export const LeaveGuardProvider = ({ children }: { children: ReactNode }) => {
  const texts = useRef(new Map<symbol, string>());
  const guard = useMemo<LeaveGuard>(
    () => ({
      hold: (text) => {
        const key = Symbol();
        texts.current.set(key, text);
        return () => {
          texts.current.delete(key);
        };
      },
      held: () => texts.current.values().next().value,
    }),
    []
  );
  return (
    <LeaveGuardContext.Provider value={guard}>
      <BackGuard />
      {children}
    </LeaveGuardContext.Provider>
  );
};

/** The router numbers the entries it adds to the history, from 0. */
export const historyIndex = (): number | null =>
  ((window.history.state ?? {}) as { idx?: number | null }).idx ?? null;

/** "Back" (browser, phone) cannot be refused, only undone: at once, before the
 *  router hears of it, so that nothing is added to the history. Then it closes
 *  the open dialog, or the page asks as its navigation does. */
const BackGuard = () => {
  const { held } = useContext(LeaveGuardContext);
  const leave = useLeave();
  const location = useLocation();
  const here = useRef<number | null>(null);
  useLayoutEffect(() => {
    here.current = historyIndex();
  }, [location]);

  useLayoutEffect(() => {
    let undoing = false;
    let agreed = false;
    const onPop = (event: PopStateEvent) => {
      const index = historyIndex();
      const steps = index === null || here.current === null ? 0 : index - here.current;
      if (undoing) {
        event.stopImmediatePropagation();
        if (steps) window.history.go(-steps); // another "back" came in between
        else undoing = false;
        return;
      }
      const close = topDialog();
      if (agreed || !steps || (!close && held() === undefined)) {
        agreed = false;
        return;
      }
      event.stopImmediatePropagation();
      undoing = true;
      window.history.go(-steps);
      if (close) return close();
      leave(() => {
        agreed = true;
        window.history.go(steps);
      });
    };
    // Out of the app (its first page, a reload) only the browser can ask.
    const onUnload = (event: BeforeUnloadEvent) => {
      if (held() !== undefined) event.preventDefault();
    };
    window.addEventListener("popstate", onPop, true);
    window.addEventListener("beforeunload", onUnload);
    return () => {
      window.removeEventListener("popstate", onPop, true);
      window.removeEventListener("beforeunload", onUnload);
    };
  }, [held, leave]);

  return null;
};

/** While `unsaved` is true, the navigation and "back" ask before they leave the page. */
export function useUnsavedChanges(unsaved: boolean, text = "Auf dieser Seite ist etwas noch nicht gespeichert."): void {
  const { hold } = useContext(LeaveGuardContext);
  useEffect(() => (unsaved ? hold(text) : undefined), [unsaved, text, hold]);
}

/** Runs `leave` right away, or once the person agreed to lose what is unsaved. */
export function useLeave(): (leave: () => void) => void {
  const { held } = useContext(LeaveGuardContext);
  const confirm = useConfirm();
  return useCallback(
    (leave) => {
      const text = held();
      if (text === undefined) return leave();
      void confirm({ title: "Seite verlassen?", text, confirmLabel: "Verlassen", danger: true }).then((sure) => {
        if (sure) leave();
      });
    },
    [held, confirm]
  );
}

/** A link of the navigation. */
export const GuardedLink = ({ onClick, ...props }: LinkProps) => {
  const { held } = useContext(LeaveGuardContext);
  const leave = useLeave();
  const navigate = useNavigate();
  const here = createPath(useLocation());
  const there = createPath(useResolvedPath(props.to));

  const handleClick = (event: MouseEvent<HTMLAnchorElement>) => {
    onClick?.(event);
    // Nothing to lose here, or the click opens another tab.
    const newTab = event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey;
    if (event.defaultPrevented || newTab || here === there || held() === undefined) return;
    event.preventDefault();
    leave(() => navigate(props.to));
  };

  return <Link {...props} onClick={handleClick} />;
};
