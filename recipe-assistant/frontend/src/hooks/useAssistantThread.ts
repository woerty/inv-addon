import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  applyProposal,
  askAssistant,
  createThread,
  dismissProposal,
  getThread,
  stopTurn,
} from "../api/client";
import type { DisplayItem, ProposalCard, ThreadDetail } from "../types";
import { errorText, isRefusal, ReasonedError } from "../utils/format";
import { followTurn, type LiveAnswer } from "./followTurn";
import { noAnswer, withLimit } from "./sharedData";
import { fillCart, mayFillCart } from "./usePicnicCart";
import { OWN_LIMIT_MS } from "./useRead";
import { useOnLook, useOnReturn, useWhileVisible } from "./whileVisible";

/** While something goes on that no stream tells about: a cart that is being
 *  filled, or an answer whose stream does not work. */
const POLL_MS = 2_000;
/** Else: somebody may have asked something on another device. */
const LOOK_MS = 20_000;

const pause = (ms: number) => new Promise((resolve) => window.setTimeout(resolve, ms));
const inTime = <T>(request: Promise<T>) => withLimit(request, OWN_LIMIT_MS, noAnswer());

/** A question with everything that belongs to its answer. */
export interface Turn {
  id: number;
  status: DisplayItem["status"];
  cost: number;
  question: string;
  author: string;
  labels: string[];
  notes: string[];
  text: string;
  cards: ProposalCard[];
  error: string;
}

const turnsOf = (items: DisplayItem[]): Turn[] => {
  const turns = new Map<number, Turn>();
  for (const item of items) {
    const { turn_id: id, status, cost_usd_micros: cost } = item;
    const turn = turns.get(id) ?? {
      id, status, cost, question: "", author: "", labels: [], notes: [], text: "", cards: [], error: "",
    };
    turns.set(id, turn);
    if (item.type === "question") Object.assign(turn, { question: item.text, author: item.author });
    else if (item.type === "tools") turn.labels = item.labels;
    else if (item.type === "notes") turn.notes = item.notes;
    else if (item.type === "proposal") turn.cards.push(item.card);
    else if (item.type === "error") turn.error = item.text;
    // What an answer that was cut off had said, below the parts that were complete.
    else turn.text = [turn.text, item.text].filter(Boolean).join("\n\n");
  }
  return [...turns.values()];
};

const cardsOf = (thread: ThreadDetail | null): ProposalCard[] =>
  (thread?.items ?? []).flatMap((item) => (item.type === "proposal" ? [item.card] : []));

const lastQuestion = (thread: ThreadDetail | null) => {
  const questions = (thread?.items ?? []).flatMap((item) => (item.type === "question" ? [item] : []));
  return questions[questions.length - 1];
};

type CartCard = Extract<ProposalCard, { kind: "cart" }>;

/** The cart cards whose end this app waits for. */
const beingFilled = new Set<number>();

/** The backend fills the cart from a card in the background. Until that is over the
 *  app's cart stays taken, also when the page is left, and then it is read again.
 *  `begin` comes first, in the same turn. */
const waitForCart = (threadId: number, card: CartCard, begin?: () => Promise<void>): Promise<void> => {
  beingFilled.add(card.id);
  const untilFilled = async () => {
    await begin?.();
    while (beingFilled.has(card.id)) { // else it took too long, and nobody waits any more
      await pause(POLL_MS);
      const running = await inTime(getThread(threadId)).then(
        (thread) => cardsOf(thread).some(({ id, status }) => id === card.id && status === "running"),
        (e) => !isRefusal(e)
      );
      if (!running) return;
    }
  };
  return fillCart(card.payload.lines.length, untilFilled, () => true).finally(() => beingFilled.delete(card.id));
};

/** Answers as soon as the card has been accepted. */
const applyCart = (threadId: number, card: CartCard): Promise<ProposalCard> =>
  new Promise((resolve, reject) => {
    waitForCart(threadId, card, async () => resolve(await inTime(applyProposal(card.id)))).catch(reject);
  });

const carryOut = (threadId: number, card: ProposalCard): Promise<ProposalCard> => {
  if (card.kind === "cart") return applyCart(threadId, card);
  const applied = inTime(applyProposal(card.id));
  return card.kind === "plan" ? applied : mayFillCart(applied);
};

/** What the app knows of a tap on a card, until the card says it itself. */
export interface Decision {
  /** No more taps: the answer, or a look at the card after none came, is on its way. */
  busy: boolean;
  problem?: string;
}

type Options = {
  /** The conversation begins with the first question. */
  onCreated: (id: number) => void;
  onGone: () => void;
};

/** One conversation. `firstId` null: a new one. */
export function useAssistantThread(firstId: number | null, { onCreated, onGone }: Options) {
  const id = useRef(firstId);
  const events = useRef({ onCreated, onGone });
  events.current = { onCreated, onGone };

  const [thread, setThread] = useState<ThreadDetail | null>(null);
  const known = useRef<ThreadDetail | null>(null);
  const [readError, setReadError] = useState<string | null>(null);
  const [live, setLive] = useState<LiveAnswer | null>(null);
  /** The answer whose stream is over, though the conversation may not say so yet. */
  const [unheard, setUnheard] = useState<number | null>(null);
  /** Sent, and not in the conversation yet. `turnId` null: no answer to that yet. */
  const [asked, setAsked] = useState<{ text: string; turnId: number | null } | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [stopping, setStopping] = useState(false);
  const [decisions, setDecisions] = useState<Record<number, Decision>>({});

  // --- Reading ---

  const newest = useRef(0); // number of the last read
  const shown = useRef(0); // number of the one on screen; no older one replaces it
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);

  const read = useCallback(async (): Promise<void> => {
    if (id.current === null) return;
    const number = ++newest.current;
    try {
      const answer = await inTime(getThread(id.current));
      if (number < shown.current) return;
      shown.current = number;
      known.current = answer;
      setThread(answer);
      setReadError(null);
    } catch (e) {
      if (number !== newest.current || !alive.current) return;
      if (e instanceof ReasonedError && e.status === 404) events.current.onGone();
      else setReadError(errorText(e, "Das Gespräch ließ sich nicht laden."));
    }
  }, []);

  /** Until an answer from after this moment is on screen, however long it takes. */
  const readForSure = useCallback(async () => {
    const wanted = newest.current + 1;
    while (alive.current) {
      await read();
      if (shown.current >= wanted) return;
      await pause(POLL_MS);
    }
  }, [read]);

  const sending = useRef(false);
  const reading = useRef(false);
  /** For what comes by itself: not twice at a time, nor while a question is sent. */
  const look = useCallback(async () => {
    if (reading.current || sending.current) return;
    reading.current = true;
    await read();
    reading.current = false;
  }, [read]);

  const runningTurn = thread?.running_turn_id ?? null;
  const cards = useMemo(() => cardsOf(thread), [thread]);
  const missing = asked !== null && !thread?.items.some(({ turn_id }) => turn_id === asked.turnId);
  const waiting =
    (runningTurn !== null && runningTurn === unheard) ||
    cards.some(({ status }) => status === "running") ||
    (missing && asked.turnId !== null);
  useOnLook(look);
  useWhileVisible(look, waiting ? POLL_MS : LOOK_MS);

  // One that is filled without a tap here, as far as this app knows: the page was
  // reloaded, the answer to the tap got lost, or somebody tapped elsewhere.
  useEffect(() => {
    for (const card of cards) {
      if (card.kind === "cart" && card.status === "running" && !beingFilled.has(card.id) && id.current !== null) {
        waitForCart(id.current, card).catch(() => undefined); // the cart says what is wrong
      }
    }
  }, [cards]);

  // --- The answer ---

  useEffect(() => {
    if (runningTurn === null || runningTurn === unheard) return;
    return followTurn(runningTurn, {
      show: setLive,
      onCard: read,
      onEnd: () => {
        setUnheard(runningTurn);
        void read();
      },
    });
  }, [runningTurn, unheard, read]);

  // A stream that failed may work again after a while in the pocket.
  useOnReturn(useCallback(() => setUnheard(null), []));

  // --- Asking ---

  /** False when the question did not get through; `problem` says why. */
  const send = useCallback(
    async (text: string): Promise<boolean> => {
      if (sending.current) return false;
      sending.current = true;
      setProblem(null);
      setAsked({ text, turnId: null });
      const before = lastQuestion(known.current)?.turn_id ?? 0;
      try {
        if (id.current === null) {
          id.current = (await inTime(createThread())).id;
          events.current.onCreated(id.current);
        }
        const { turn_id } = await inTime(askAssistant(id.current, text));
        setAsked({ text, turnId: turn_id });
        await read();
        return true;
      } catch (e) {
        // Somebody else may have asked; and without an answer the question may have got through.
        await read();
        setAsked(null);
        const now = lastQuestion(known.current);
        if (!isRefusal(e) && now && now.turn_id > before && now.text === text) return true;
        setProblem(errorText(e, "Die Frage ließ sich nicht senden."));
        return false;
      } finally {
        sending.current = false;
      }
    },
    [read]
  );

  const stop = useCallback(async () => {
    if (runningTurn === null) return;
    setStopping(true);
    setProblem(null);
    try {
      await inTime(stopTurn(runningTurn));
    } catch (e) {
      setProblem(errorText(e, "Die Antwort ließ sich nicht stoppen."));
    }
    await read();
    setStopping(false);
  }, [runningTurn, read]);

  // --- Cards ---

  const deciding = useRef(new Set<number>());
  const decide = useCallback(
    async (card: ProposalCard, request: () => Promise<ProposalCard>) => {
      if (deciding.current.has(card.id)) return; // the second tap of a double one
      deciding.current.add(card.id);
      const note = (decision: Decision) => setDecisions((all) => ({ ...all, [card.id]: decision }));
      note({ busy: true });
      let problem: string | undefined;
      try {
        const now = await request();
        shown.current = newest.current + 1; // a read under way has the card as it was
        newest.current = shown.current;
        if (known.current) {
          known.current = {
            ...known.current,
            items: known.current.items.map((item) =>
              item.type === "proposal" && item.card.id === now.id ? { ...item, card: now } : item
            ),
          };
          setThread(known.current);
        }
      } catch (e) {
        problem = isRefusal(e) ? errorText(e) : "Keine klare Antwort. Nachgesehen: Die Karte wartet noch.";
        await readForSure();
      }
      deciding.current.delete(card.id);
      note({ busy: false, problem });
    },
    [readForSure]
  );
  const apply = useCallback(
    (card: ProposalCard) => void decide(card, () => carryOut(id.current ?? 0, card)),
    [decide]
  );
  const dismiss = useCallback(
    (card: ProposalCard) => void decide(card, () => inTime(dismissProposal(card.id))),
    [decide]
  );

  // --- What the page shows ---

  const turns = useMemo(() => turnsOf(thread?.items ?? []), [thread]);
  return {
    /** null: not read yet, or a new one without a question. */
    thread,
    loading: firstId !== null && thread === null && readError === null && asked === null,
    readError,
    turns,
    /** The question that is not among them yet. */
    asked: missing ? asked.text : null,
    runningTurn,
    live: live !== null && live.turnId === runningTurn ? live : null,
    problem,
    stopping,
    decisions,
    read,
    send,
    stop,
    apply,
    dismiss,
  };
}
