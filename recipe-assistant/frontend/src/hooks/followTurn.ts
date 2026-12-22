import { turnEventsUrl } from "../api/client";
import type { TurnEvent, TurnEvents } from "../types";
import { isVisible } from "./whileVisible";

/** What is seen of an answer on its way. */
export interface LiveAnswer {
  turnId: number;
  text: string;
  /** What Claude is doing, for the line below the text. */
  activity: string;
}

/** Often enough to look like writing, without drawing the page for every word. */
const DRAW_MS = 60;
/** Without a single event between them, the stream is given up. */
const MAX_FAILURES = 3;
/** Hidden for longer than this, a phone may have dropped the stream without saying so. */
const DROPPED_MS = 5_000;

type Listener = {
  show: (live: LiveAnswer) => void;
  /** There is a new card; it is in the conversation. */
  onCard: () => void;
  /** Nothing more comes from here: the answer has ended, or the stream does not
   *  work. The conversation says which. */
  onEnd: () => void;
};

/** Follows an answer from its beginning; returns how to stop that. */
export function followTurn(turnId: number, { show, onCard, onEnd }: Listener): () => void {
  let source: EventSource | null = null;
  let seen = 0; // the id of the last event
  let failures = 0;
  let timer = 0;
  let hiddenAt = Infinity;
  const looked = new Set<string>();
  const live: LiveAnswer = { turnId, text: "", activity: "denkt nach …" };

  const draw = () => {
    window.clearTimeout(timer);
    timer = 0;
    show({ ...live });
  };

  const stop = () => {
    source?.close();
    window.clearTimeout(timer);
    document.removeEventListener("visibilitychange", onVisibility);
  };
  const end = () => {
    draw();
    stop();
    onEnd();
  };

  const handle: { [Type in TurnEvent]: (data: TurnEvents[Type]) => void } = {
    status: ({ text }) => {
      live.activity = text;
    },
    tool: ({ name, label, phase, detail }) => {
      if (phase === "run") {
        looked.add(label);
        if (name === "search_picnic" && detail) live.activity = `sucht bei Picnic: „${detail}“`;
        else live.activity = `sieht nach: ${label}${detail ? ` (${detail})` : ""}`;
      } else if (phase === "end") {
        live.activity = `hat nachgesehen: ${[...looked].join(", ")}`;
      }
    },
    text: ({ text }) => {
      live.text += text;
      live.activity = "schreibt …";
    },
    reset: ({ text }) => {
      live.text = text;
      live.activity = "denkt nach …";
    },
    proposal: onCard,
    done: end,
    error: end,
  };

  const listen = <Type extends TurnEvent>(on: EventSource, type: Type) =>
    on.addEventListener(type, (event: Event) => {
      const { data, lastEventId } = event as MessageEvent<string | undefined>;
      if (data === undefined) {
        // Only for "error": the browser's own, the connection broke. It connects again by
        // itself and goes on after the last event, unless the answer was no stream.
        failures += 1;
        if (on.readyState === EventSource.CLOSED || failures >= MAX_FAILURES) end();
        return;
      }
      failures = 0;
      seen = Number(lastEventId) || seen;
      timer ||= window.setTimeout(draw, DRAW_MS);
      handle[type](JSON.parse(data) as TurnEvents[Type]);
    });

  const connect = () => {
    source?.close();
    source = new EventSource(turnEventsUrl(turnId, seen));
    for (const type of Object.keys(handle) as TurnEvent[]) listen(source, type);
  };

  function onVisibility() {
    if (isVisible() && Date.now() - hiddenAt > DROPPED_MS) connect();
    hiddenAt = isVisible() ? Infinity : Date.now();
  }

  document.addEventListener("visibilitychange", onVisibility);
  connect();
  return stop;
}
