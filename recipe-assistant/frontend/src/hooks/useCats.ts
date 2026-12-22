import { useEffect } from "react";
import { createCatFeeding, getCatFeedings, getCatsStatus } from "../api/client";
import { useNotification } from "../components/NotificationProvider";
import { toISO } from "../components/planner/plannerUtils";
import type { CatFeeding, CatFood, CatsStatus } from "../types";
import { errorText, formatPortion, isRefusal } from "../utils/format";
import { createKeptState } from "./keptState";
import { noAnswer, withLimit } from "./sharedData";
import { FIRST_LIMIT_MS, OWN_LIMIT_MS } from "./useRead";
import { useOnLook, useWhileVisible } from "./whileVisible";

/** The terminal and the other phone write into the same log. */
const POLL_MS = 60_000;
/** Without an answer by then the request is given up and the log looked at. */
const FEED_LIMIT_MS = 10_000;
/** The buttons stay locked this long after an entry: the second half of a
 *  double tap is no second feeding. */
const SETTLE_MS = 1_000;
/** What was said about a feeding without an answer is old news after this. */
const NOTE_MS = 10 * 60_000;
/** So far back that a feeding entered for an earlier time is found, too. */
const LOOK_BACK = 1000;

export interface Feeding {
  food: CatFood;
  amount: number;
  /** ISO time; left out for now. */
  fedAt?: string;
}

/** A feeding whose request is under way or got no answer. */
interface Sent extends Feeding {
  /** The device's clock at the tap. */
  tappedAt: number;
  /** The newest entry known then: ours comes after it. */
  afterId: number;
}

interface CatsState {
  status: CatsStatus | null;
  /** The day it was read on: its sums are for that one. */
  day: string | null;
  /** The newest read failed; `status` is the state before. */
  error: string | null;
  sent: Sent | null;
  /** sending: the request is out; entered: it came through a moment ago.
   *  Without an answer: looking: the log is read; unclear: that failed, too;
   *  missing: nothing of the kind is in the log so far. */
  phase: "idle" | "sending" | "entered" | "looking" | "unclear" | "missing";
  /** There was no answer, but the log has an entry like it. It may be from
   *  the other phone or the terminal, so a person has to look. */
  found: boolean;
}

// Outside of the pages: "Heute" and "Katzen" offer the same buttons, and a
// feeding that is on its way locks both, also when the person goes from one to
// the other meanwhile.
const cats = createKeptState<CatsState>({
  status: null,
  day: null,
  error: null,
  sent: null,
  phase: "idle",
  found: false,
});
const change = (part: Partial<CatsState>) => cats.set((now) => ({ ...now, ...part }));

const isLocked = (phase: CatsState["phase"]) => phase !== "idle" && phase !== "missing";

let newest = 0;

/** Read what the cats got; after a failure what was known stays. */
export async function loadCats(): Promise<void> {
  const turn = ++newest;
  const day = toISO(new Date());
  const { status: known, error } = cats.get();
  const limit = known === null && error === null ? FIRST_LIMIT_MS : OWN_LIMIT_MS;
  try {
    const status = await withLimit(getCatsStatus(), limit, noAnswer());
    if (turn === newest) change({ status, day, error: null });
  } catch (e) {
    if (turn === newest) change({ error: errorText(e, "Fehler beim Laden") });
  }
}

/** Unlocks after `feed` has told the page that it is entered: that empties its
 *  fields, and Enter must not find the amount again. */
const unlockSoon = () => window.setTimeout(() => change({ phase: "idle" }), SETTLE_MS);

const isEntryOf = (sent: Sent, entry: CatFeeding): boolean =>
  entry.id > sent.afterId &&
  entry.food === sent.food.name &&
  entry.unit === sent.food.unit &&
  entry.amount === sent.amount &&
  (sent.fedAt === undefined
    ? entry.seconds_ago <= (Date.now() - sent.tappedAt) / 1000 + 1
    : new Date(entry.fed_at).getTime() === new Date(sent.fedAt).getTime());

/** A feeding got no answer: is there one like it in the log? */
async function lookForFeeding(): Promise<boolean> {
  const { sent, phase } = cats.get();
  if (sent === null || phase === "looking") return false;
  change({ phase: "looking" });
  const [entries] = await Promise.all([
    withLimit(getCatFeedings(LOOK_BACK), OWN_LIMIT_MS, noAnswer()).catch(() => null),
    loadCats(),
  ]);
  if (entries === null) {
    change({ phase: "unclear" });
    return false;
  }
  const found = entries.some((entry) => isEntryOf(sent, entry));
  change({ phase: found ? "entered" : "missing", found });
  if (found) unlockSoon();
  return found;
}

/** Nothing more to say about the last feeding, unless it is under way. */
const dropNote = () => {
  const { phase } = cats.get();
  if (phase === "missing") change({ phase: "idle", sent: null });
  else if (phase === "idle" || phase === "entered") change({ sent: null, found: false });
};

/** What is on screen, read again; a feeding nobody knows about is looked for. */
const refresh = async (): Promise<void> => {
  const { sent } = cats.get();
  if (sent && Date.now() - sent.tappedAt > NOTE_MS) dropNote();
  if (["unclear", "missing"].includes(cats.get().phase)) await lookForFeeding();
  else await loadCats();
};

const enter = ({ food, amount, fedAt }: Feeding): Promise<CatFeeding> => {
  const request = new AbortController();
  const timer = window.setTimeout(() => request.abort(), FEED_LIMIT_MS);
  return createCatFeeding(
    { food_id: food.id, amount, ...(fedAt && { fed_at: fedAt }) },
    request.signal
  ).finally(() => window.clearTimeout(timer));
};

/** `sums` is null while only another day's are known. */
const fedToday = (sums: CatsStatus["today"] | null): string => {
  if (sums === null) return "Heute: noch nicht bekannt";
  if (sums.length === 0) return "Heute noch nichts";
  return `Heute: ${sums.map((sum) => formatPortion(sum.amount, sum.unit, sum.food)).join(" · ")}`;
};

/** What the cats got, and entering more. The status is read when a page with
 *  it opens or comes back to the front, every minute, and on a new day. */
export function useCats(now: Date) {
  const { status, day: readOn, error, phase, found } = cats.use();
  const { notify } = useNotification();
  const today = toISO(now);

  useEffect(dropNote, []); // it was said on the page before
  useOnLook(refresh);
  useWhileVisible(refresh, POLL_MS);
  useEffect(() => {
    const { day } = cats.get();
    if (day !== null && day !== today) void refresh();
  }, [today]);

  /** Enters it once; true when it is in the log. While one is on its way
   *  nothing else is entered, also not by a second tap that comes before the
   *  buttons are drawn as locked. */
  const feed = async (feeding: Feeding): Promise<boolean> => {
    if (isLocked(cats.get().phase)) return false;
    const afterId = cats.get().status?.last?.id ?? 0;
    change({ phase: "sending", sent: { ...feeding, tappedAt: Date.now(), afterId }, found: false });
    try {
      await enter(feeding);
    } catch (e) {
      if (!isRefusal(e)) return lookForFeeding();
      change({ phase: "idle", sent: null });
      notify(errorText(e), "error");
      return false;
    }
    change({ phase: "entered", sent: null });
    notify(`${formatPortion(feeding.amount, feeding.food.unit, feeding.food.name)} eingetragen`, "success");
    // The next tap sees what this one did.
    await loadCats();
    unlockSoon();
    return true;
  };

  return {
    status,
    /** In words, what they got today. */
    today: fedToday(readOn === today ? (status?.today ?? null) : null),
    error,
    phase,
    found,
    locked: isLocked(phase),
    feed,
    refresh,
  };
}
