import { useSyncExternalStore } from "react";
import { errorText, GenericError, isRefusal } from "../utils/format";

/** After a failed load, pages opened meanwhile show the error instead of
 *  asking again: a Picnic that refuses must not be asked once per page. */
const RETRY_MS = 60_000;

/** The backend may never answer: the Picnic library waits for Picnic without a
 *  limit. Without one here a request that hangs would hold up every later one. */
export const ANSWER_LIMIT_MS = 45_000;

/** The answer, or `late` once `ms` have passed; a later answer is ignored. */
export const withLimit = <R>(answer: Promise<R>, ms: number, late: Error): Promise<R> =>
  new Promise((resolve, reject) => {
    const timer = window.setTimeout(() => reject(late), ms);
    answer.then(resolve, reject).finally(() => window.clearTimeout(timer));
  });

/** A read that took longer than `ANSWER_LIMIT_MS`. */
export const noAnswer = () => new GenericError("Der Server antwortet nicht.");

const changeUnclear = () => new Error("Keine Antwort vom Server. Was jetzt gilt, wird neu gelesen.");

interface Snapshot<T> {
  /** What is known; null before the first answer and after a failed load. */
  data: T | null;
  /** The last answer that came through, also after a failed load: for what may
   *  show an old one and says so. Null once it must not be used any more. */
  last: T | null;
  /** When `last` was asked for. */
  askedAt: number;
  error: string | null;
  /** Changes that wait, run, or may have got through and are looked up. */
  pending: number;
  /** Those of them that don't say what they change. */
  filling: number;
  /** Counts what may have changed it from elsewhere. An answer from before the
   *  last time is not the current state. */
  expired: number;
}

/** One answer of the server, shared by every component that shows it: read
 *  once for the whole app instead of once per page.
 *
 *  An answer never overwrites a newer one. Changes run one after the other,
 *  and a load that was asked for before the last change is dropped. */
export function createSharedData<T>(read: () => Promise<T>, failure: string) {
  let snapshot: Snapshot<T> = {
    data: null,
    last: null,
    askedAt: -Infinity,
    error: null,
    pending: 0,
    filling: 0,
    expired: 0,
  };
  const listeners = new Set<() => void>();
  /** How many changes there were; a load remembers the count it started with. */
  let changes = 0;
  let running: { promise: Promise<T | null>; changes: number } | null = null;
  let queue: Promise<unknown> = Promise.resolve();
  let seen = 0; // what `expired` was when `data` was asked for
  let failedAt = -Infinity;
  let beingUsed = false; // see `use`

  const publish = (part: Partial<Snapshot<T>>) => {
    snapshot = { ...snapshot, ...part };
    listeners.forEach((listener) => listener());
  };
  const subscribe = (listener: () => void) => {
    listeners.add(listener);
    return () => {
      listeners.delete(listener);
    };
  };
  const getSnapshot = () => snapshot;

  /** Read it now; answers with what is known then, null after a failure. What
   *  was known stays on screen meanwhile. */
  const load = (): Promise<T | null> => {
    if (running?.changes === changes) return running.promise;
    const before = changes;
    const now = Date.now();
    const { expired } = snapshot;
    if (snapshot.error !== null) publish({ data: null, error: null });
    const promise: Promise<T | null> = withLimit(read(), ANSWER_LIMIT_MS, noAnswer())
      .then(
        (data) => {
          if (before !== changes) return;
          seen = expired;
          publish({ data, last: data, askedAt: now, error: null });
        },
        (e) => {
          if (before !== changes) return;
          failedAt = Date.now();
          publish({ data: null, error: errorText(e, failure) });
        }
      )
      .then(() => {
        // Overtaken by a newer load: that one knows.
        if (running !== null && running.promise !== promise) return running.promise;
        running = null;
        return snapshot.data;
      });
    running = { promise, changes };
    return promise;
  };

  /** Something else changed it, without telling the new state: read it again.
   *  `forget` when what is known must not be used any more. */
  const reload = (forget = false): Promise<T | null> => {
    changes += 1;
    if (forget) publish({ data: null, last: null, error: null });
    return load();
  };

  const count = (by: number, filling: boolean) =>
    publish({
      pending: snapshot.pending + by,
      filling: snapshot.filling + (filling ? by : 0),
    });

  /** Runs `request` once everything before it is settled, and `done` or
   *  `failed` before anything after it starts. */
  const inTurn = <R>(
    request: () => Promise<R>,
    done: (result: R) => unknown,
    failed: (e: unknown) => unknown,
    filling = false
  ): Promise<R> => {
    count(1, filling);
    const result = queue.then(request);
    queue = result.then(done, failed).then(() => count(-1, filling));
    return result;
  };
  const nothing = () => undefined;
  /** It may have changed from elsewhere: `loadIfOlder` reads it again. A
   *  reading under way may have come too early and starts anew. */
  const expire = (): void => {
    publish({ expired: snapshot.expired + 1 });
    if (running !== null) void reload();
  };
  /** Unless the change was clearly refused, it may have got through. */
  const lookUp = (e: unknown) => (isRefusal(e) ? undefined : reload());

  return {
    /** The value in a component; it does not load by itself. */
    useData: () => useSyncExternalStore(subscribe, getSnapshot),
    /** Goes up whenever it changed or may have, as far as this app knows:
     *  what was derived from it at another number is out of date. */
    revision: () => changes + snapshot.expired,
    load,
    reload,

    /** Read it unless the known answer is younger than `maxAge` ms. Not while
     *  it is being used up: half gone says nothing, and the end of that reads
     *  or marks it. After a failure it is tried again once `retryAfter` ms have
     *  passed. With `byAge` a younger answer is good enough even when something
     *  may have changed it since (`expire`). */
    loadIfOlder: (maxAge: number, { retryAfter = RETRY_MS, byAge = false } = {}): void => {
      if (beingUsed) return;
      const now = Date.now();
      const current = byAge || seen === snapshot.expired;
      // From later than now: the clock was set back, so nobody knows how old.
      const within = (at: number, age: number) => at <= now && now - at <= age;
      const fresh = snapshot.data !== null && current && within(snapshot.askedAt, maxAge);
      const refused = snapshot.error !== null && within(failedAt, retryAfter);
      if (!fresh && !refused) void load();
    },

    /** A change that answers with the new state; rejects when it fails. */
    change: (request: () => Promise<T>): Promise<void> =>
      inTurn(
        async () => {
          const now = Date.now();
          const { expired } = snapshot;
          const data = await withLimit(request(), ANSWER_LIMIT_MS, changeUnclear());
          changes += 1;
          seen = expired;
          publish({ data, last: data, askedAt: now, error: null });
        },
        nothing,
        lookUp
      ),

    /** A change that answers with something else. If that says it was
     *  `touched`, the new state is read before the answer is passed on.
     *  `check` runs in the same turn, right before the request: when it throws,
     *  nothing is sent. It must end by itself, `limit` is the request's alone. */
    fill: <R>(
      request: () => Promise<R>,
      limit: number,
      touched: (result: R) => boolean,
      check?: () => Promise<void>
    ): Promise<R> => {
      let sent = false;
      const result = inTurn(
        async () => {
          await check?.();
          sent = true;
          return withLimit(request(), limit, changeUnclear());
        },
        (answer) => (touched(answer) ? reload() : undefined),
        (e) => (sent ? lookUp(e) : undefined),
        true
      );
      return queue.then(() => result);
    },

    /** Read it anew once every change is through, for a decision that must
     *  rest on what is true now. One reading under way since the last change is
     *  joined: Picnic need not be asked twice at the same moment. */
    readInTurn: (): Promise<T | null> => inTurn(load, nothing, nothing),

    /** Something that uses it up (an order): no change starts before it is
     *  over. What was known is forgotten then. After a clear no it stands, but
     *  is read again when it is next shown: the reason may lie in it. */
    use: <R>(request: () => Promise<R>, limit: number): Promise<R> =>
      inTurn(
        () => {
          beingUsed = true;
          return withLimit(request(), limit, changeUnclear());
        },
        () => {
          beingUsed = false;
          return reload(true);
        },
        (e) => {
          beingUsed = false;
          return isRefusal(e) ? expire() : reload(true);
        }
      ),

    expire,
  };
}
