import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { getGroomLog, getGroomerStatus, groomLogAction, runGroomer } from "../api/client";
import { useNotification } from "../components/NotificationProvider";
import type { GroomLogAction, GroomLogEntry, GroomerStatus } from "../types";
import { errorText } from "../utils/format";
import { noAnswer, withLimit } from "./sharedData";
import { OWN_LIMIT_MS } from "./useRead";

/** Log entries per request ("Mehr laden"). */
export const LOG_PAGE = 50;
/** Status reads while a run goes on, and otherwise (a run can start by itself). */
const POLL_RUNNING_MS = 3_000;
const POLL_IDLE_MS = 60_000;
/** Status reads after one failed (the add-on restarting, say). */
const POLL_FAILED_MS = 10_000;

const sleep = (ms: number) => new Promise((resolve) => window.setTimeout(resolve, ms));

// One status for the badge in the navigation and the page, so what the page
// does shows in the badge at once. `error` is set while the newest read
// failed; `status` then still holds the last one that came through.
interface StatusSnapshot {
  status: GroomerStatus | null;
  error: string | null;
}
let snapshot: StatusSnapshot = { status: null, error: null };
let statusSeq = 0;
const statusListeners = new Set<() => void>();
const getSnapshot = () => snapshot;

const publish = (next: StatusSnapshot) => {
  snapshot = next;
  statusListeners.forEach((listener) => listener());
};

const subscribeStatus = (listener: () => void) => {
  statusListeners.add(listener);
  return () => {
    statusListeners.delete(listener);
  };
};

/** Read the status into the shared store; rejects when it can't be read.
 *  An answer (or failure) that a newer request overtook changes nothing. */
export async function loadGroomerStatus(): Promise<GroomerStatus> {
  const seq = ++statusSeq;
  try {
    const status = await withLimit(getGroomerStatus(), OWN_LIMIT_MS, noAnswer());
    if (seq === statusSeq) publish({ status, error: null });
    return status;
  } catch (e) {
    if (seq === statusSeq) publish({ status: snapshot.status, error: errorText(e) });
    throw e;
  }
}

/** Read the status; a failure only lands in the store (the page shows it). */
export const loadGroomerQuietly = (): Promise<void> => loadGroomerStatus().then(
  () => undefined,
  () => undefined
);

/** The status as far as known, and whether the newest read failed. Reads
 *  nothing: useBadgeLoading (hooks/useNavBadges.ts) keeps it loaded. */
export const useGroomerStatus = (): StatusSnapshot => useSyncExternalStore(subscribeStatus, getSnapshot);

/** For the navigation: entries that wait for a person. Reads only what is
 *  there; useBadgeLoading (hooks/useNavBadges.ts) keeps it loaded. */
export function useGroomerBadge(): number {
  return useSyncExternalStore(subscribeStatus, getSnapshot).status?.open ?? 0;
}

/** The groomer links products by itself: it is switched on and has a key for
 *  Claude. False until the status is known. Read again when `active` turns
 *  true (a dialog opening, say). */
export function useGroomerReady(active: boolean): boolean {
  const { status } = useSyncExternalStore(subscribeStatus, getSnapshot);
  useEffect(() => {
    if (active) void loadGroomerQuietly();
  }, [active]);
  return !!status && status.enabled && status.has_key;
}

/** Wait until no groomer run goes on any more (after runGroomer, say) and
 *  return the state then; null once `cancelled()` says to stop waiting. */
export async function waitForGroomer(cancelled: () => boolean): Promise<GroomerStatus | null> {
  let status = await loadGroomerStatus();
  while (status.running) {
    await sleep(POLL_RUNNING_MS);
    if (cancelled()) return null;
    status = await loadGroomerStatus();
  }
  return status;
}

export type GroomView = "open" | "all";

/** Still waits for a person (what the "Zu prüfen" view lists). */
const isOpen = (entry: GroomLogEntry) =>
  entry.unsure && (entry.status === "applied" || entry.status === "suggested");

/** Everything the page "Pflege" shows and does: the status (read every 3 s
 *  while a run goes on), the log in two views, its actions and "run now".
 *  `statusError` / `listError`: the newest read failed; the page says so and
 *  offers `retryStatus` / `retryList`. */
export function useGroomer() {
  const { notify } = useNotification();
  const { status, error: statusError } = useSyncExternalStore(subscribeStatus, getSnapshot);
  const [view, setView] = useState<GroomView>("open");
  const [entries, setEntries] = useState<GroomLogEntry[]>([]);
  const [listError, setListError] = useState<string | null>(null);
  const [hasMore, setHasMore] = useState(false);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [busy, setBusy] = useState<ReadonlySet<number>>(new Set());
  const [starting, setStarting] = useState(false);
  // Answers for an older view or an older reload are dropped.
  const loadSeq = useRef(0);

  /** First page of the current view; `quiet` keeps the rows on screen meanwhile. */
  const reload = useCallback(
    async (quiet = false) => {
      const seq = ++loadSeq.current;
      if (!quiet) {
        setEntries([]);
        setHasMore(false);
        setListError(null);
        setLoading(true);
      }
      try {
        const rows = await getGroomLog({ open: view === "open", limit: LOG_PAGE });
        if (seq !== loadSeq.current) return;
        setEntries(rows);
        setHasMore(rows.length === LOG_PAGE);
        setListError(null);
      } catch (e) {
        // The page says so where the list is (rows shown before stay).
        if (seq === loadSeq.current) setListError(errorText(e));
      } finally {
        if (seq === loadSeq.current) setLoading(false);
      }
    },
    [view]
  );

  useEffect(() => {
    reload();
  }, [reload]);

  // A failed read shows on the page (statusError), not as a notification.
  useEffect(() => {
    void loadGroomerQuietly();
  }, []);

  const running = status?.running ?? false;
  const pollMs = statusError ? POLL_FAILED_MS : running ? POLL_RUNNING_MS : POLL_IDLE_MS;
  useEffect(() => {
    const timer = window.setInterval(loadGroomerQuietly, pollMs);
    return () => window.clearInterval(timer);
  }, [pollMs]);

  // A run that finished (seen running or not) may have written entries.
  const finishedAt = status ? (status.last_run?.finished_at ?? null) : undefined;
  const seenFinish = useRef<string | null | undefined>(undefined);
  useEffect(() => {
    if (finishedAt === undefined) return;
    const before = seenFinish.current;
    seenFinish.current = finishedAt;
    if (before !== undefined && finishedAt !== null && finishedAt !== before) reload(true);
  }, [finishedAt, reload]);

  const loadMore = useCallback(async () => {
    const seq = loadSeq.current;
    // Entries acted on stay on screen but have left the "open" list on the server.
    const offset = view === "open" ? entries.filter(isOpen).length : entries.length;
    setLoadingMore(true);
    try {
      const rows = await getGroomLog({ open: view === "open", limit: LOG_PAGE, offset });
      if (seq !== loadSeq.current) return;
      setEntries((old) => {
        const known = new Set(old.map((e) => e.id));
        return [...old, ...rows.filter((row) => !known.has(row.id))];
      });
      setHasMore(rows.length === LOG_PAGE);
    } catch (e) {
      notify(errorText(e), "error");
    } finally {
      setLoadingMore(false);
    }
  }, [view, entries, notify]);

  const act = useCallback(
    async (entry: GroomLogEntry, action: GroomLogAction) => {
      setBusy((ids) => new Set(ids).add(entry.id));
      try {
        const updated = await groomLogAction(entry.id, action);
        // It stays where it is, with its new status, until the next reload.
        setEntries((old) => old.map((e) => (e.id === updated.id ? updated : e)));
      } catch (e) {
        notify(errorText(e), "error");
        reload(true); // something changed meanwhile: show how it is now
      } finally {
        setBusy((ids) => {
          const rest = new Set(ids);
          rest.delete(entry.id);
          return rest;
        });
        loadGroomerQuietly(); // open count and what is left to do
      }
    },
    [notify, reload]
  );

  const runNow = useCallback(async () => {
    setStarting(true);
    try {
      const answer = await runGroomer();
      if (!answer.started && answer.message) notify(answer.message, "info");
      await loadGroomerStatus();
    } catch (e) {
      notify(errorText(e), "error");
    } finally {
      setStarting(false);
    }
  }, [notify]);

  const refresh = useCallback(
    () => Promise.allSettled([loadGroomerStatus(), reload(true)]),
    [reload]
  );
  const retryList = useCallback(() => {
    void reload();
  }, [reload]);

  return {
    status,
    statusError,
    retryStatus: loadGroomerQuietly,
    view,
    setView,
    entries,
    listError,
    retryList,
    hasMore,
    loading,
    loadingMore,
    loadMore,
    busy,
    act,
    starting,
    runNow,
    refresh,
  };
}
