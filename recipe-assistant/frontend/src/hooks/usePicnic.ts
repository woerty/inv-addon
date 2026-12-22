import { useCallback, useRef, useState } from "react";
import {
  getPicnicStatus,
  fetchPicnicImport,
  commitPicnicImport,
  searchPicnic,
  startPicnicLogin,
  sendPicnicLoginCode,
  verifyPicnicLoginCode,
} from "../api/client";
import type {
  PicnicStatus,
  PicnicLoginChannel,
  ImportFetchResponse,
  ImportDecision,
  PicnicSearchResult,
} from "../types";
import { errorText, ReasonedError } from "../utils/format";
import { createKeptState } from "./keptState";
import { ANSWER_LIMIT_MS, noAnswer, withLimit } from "./sharedData";
import { useOnLook } from "./whileVisible";

/** Cart and open orders are asked for again when a page needs them and the
 *  known answer is older than this: the account was blocked once after a burst
 *  of requests, so a page must not cost one each time it opens. */
export const PICNIC_MAX_AGE_MS = 5 * 60_000;
/** A page that stays open asks Picnic again this often. */
export const PICNIC_REREAD_MS = 30 * 60_000;

// /picnic/status is a live round-trip to Picnic. Share one result between the
// navigation and every page instead of re-asking on each mount. Signed in, it
// is asked again after five minutes like cart and orders; a login that is lost
// before shows in their answers (`noticeLogout`). Otherwise after a minute:
// without a login the backend knows without Picnic.
const OFF_MAX_AGE_MS = 60_000;

interface PicnicStatusState {
  /** null before the first answer. */
  status: PicnicStatus | null;
  /** The newest read failed: `status` is the one before, or "off" for want of
   *  a better one. */
  failed: boolean;
}
const picnicStatus = createKeptState<PicnicStatusState>({ status: null, failed: false });
let statusFetchedAt = 0;
let statusInflight: Promise<PicnicStatus> | null = null;

const OFF: PicnicStatus = { enabled: false, needs_login: false, account: null };

function loadPicnicStatus(force = false): Promise<PicnicStatus> {
  if (statusInflight && !force) return statusInflight;
  const request: Promise<PicnicStatus> = withLimit(getPicnicStatus(), ANSWER_LIMIT_MS, noAnswer())
    .then(
      (status) => ({ status, failed: false }),
      () => ({ status: picnicStatus.get().status ?? OFF, failed: true })
    )
    .then((state) => {
      // One that was asked later (after a login, say) knows better.
      if (statusInflight === request) {
        statusInflight = null;
        statusFetchedAt = Date.now();
        picnicStatus.set(() => state);
      }
      return state.status;
    });
  statusInflight = request;
  return request;
}

/** Around a read that needs the login: when Picnic refuses for want of one,
 *  every page is told, not just the one that asked. */
export const noticeLogout = <R>(answer: Promise<R>): Promise<R> =>
  answer.catch((e) => {
    if (e instanceof ReasonedError && e.message === "picnic_reauth_required") void loadPicnicStatus(true);
    throw e;
  });

/** Read the status unless the known one is younger than `maxAge` ms. One from
 *  later than now is not: the clock was set back. */
export const loadPicnicStatusIfOlder = (maxAge: number): void => {
  const age = Date.now() - statusFetchedAt;
  if (age < 0 || age > maxAge) void loadPicnicStatus();
};

const loadStatusIfOld = () => {
  const { status, failed } = picnicStatus.get();
  loadPicnicStatusIfOlder(status?.enabled && !failed ? PICNIC_MAX_AGE_MS : OFF_MAX_AGE_MS);
};

/** The status, not older than that when a page opens or is brought back. */
export function usePicnicStatus() {
  const { status, failed } = picnicStatus.use();
  useOnLook(loadStatusIfOld);

  const refetch = useCallback(() => loadPicnicStatus(true), []);

  return { status, failed, loading: status === null, refetch };
}

export type LoginPhase =
  | "idle"
  | "starting"
  | "awaiting_2fa"
  | "sending_code"
  | "awaiting_code"
  | "verifying"
  | "success";

export function usePicnicLogin() {
  const [phase, setPhase] = useState<LoginPhase>("idle");
  const [error, setError] = useState<string | null>(null);

  const start = useCallback(async () => {
    setError(null);
    setPhase("starting");
    try {
      const r = await startPicnicLogin();
      setPhase(r.status === "ok" ? "success" : "awaiting_2fa");
    } catch (e) {
      setError(errorText(e, "Fehler beim Start"));
      setPhase("idle");
    }
  }, []);

  const sendCode = useCallback(async (channel: PicnicLoginChannel) => {
    setError(null);
    setPhase("sending_code");
    try {
      await sendPicnicLoginCode(channel);
      setPhase("awaiting_code");
    } catch (e) {
      setError(errorText(e, "Fehler beim Senden des Codes"));
      setPhase("awaiting_2fa");
    }
  }, []);

  const verify = useCallback(async (code: string) => {
    setError(null);
    setPhase("verifying");
    try {
      await verifyPicnicLoginCode(code);
      setPhase("success");
    } catch (e) {
      // Keep the user in awaiting_code so they can retry the code
      setError(errorText(e, "Der Code ließ sich nicht prüfen."));
      setPhase("awaiting_code");
    }
  }, []);

  const reset = useCallback(() => {
    setPhase("idle");
    setError(null);
  }, []);

  return { phase, error, start, sendCode, verify, reset };
}

/** The delivery that is being booked in. Outside of the page: it goes on when
 *  the person has left it, and is still busy when they come back. */
const importing = createKeptState<string | null>(null);

export function usePicnicImport() {
  const [data, setData] = useState<ImportFetchResponse | null>(null);
  const [error, setError] = useState<string | null>(null);

  /** What is shown stays meanwhile, with the decisions made on it. */
  const fetchImport = useCallback(async () => {
    setError(null);
    try {
      setData(await fetchPicnicImport());
    } catch (e) {
      setError(errorText(e, "Die Lieferungen ließen sich nicht laden."));
    }
  }, []);

  const commit = useCallback(async (delivery_id: string, decisions: ImportDecision[]) => {
    importing.set(() => delivery_id);
    try {
      return await withLimit(commitPicnicImport(delivery_id, decisions), ANSWER_LIMIT_MS, noAnswer());
    } finally {
      importing.set(() => null);
    }
  }, []);

  return { data, loading: data === null && error === null, error, importing: importing.use(), fetchImport, commit };
}

export function usePicnicSearch() {
  const [results, setResults] = useState<PicnicSearchResult[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const newest = useRef(0); // an older answer must not replace a newer one

  const search = useCallback(async (q: string) => {
    const turn = ++newest.current;
    setError(null);
    if (!q.trim()) {
      setResults([]);
      setLoading(false);
      return;
    }
    setLoading(true);
    try {
      const response = await searchPicnic(q);
      if (turn === newest.current) setResults(response.results);
    } catch (e) {
      if (turn !== newest.current) return;
      setResults([]);
      setError(errorText(e, "Die Suche ist fehlgeschlagen."));
    } finally {
      if (turn === newest.current) setLoading(false);
    }
  }, []);

  return { results, loading, error, search };
}
