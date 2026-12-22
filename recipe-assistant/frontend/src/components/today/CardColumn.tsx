import { useCallback, useEffect, useLayoutEffect, useRef, useState, type MouseEvent, type ReactNode } from "react";
import { Box, Skeleton } from "@mui/material";
import SectionCard from "../common/SectionCard";

export interface ColumnCard {
  id: string;
  /** It has something to say; else it is left out. */
  wanted: boolean;
  /** Known whether it has. */
  settled: boolean;
  card: ReactNode;
  /** For a card that is always there: stands in its place until it can, and
   *  the cards below wait for it as long as it takes. */
  waiting?: ReactNode;
}

/** How long a card that could be shown waits for one above it. */
const PATIENCE_MS = 1_000;

const CardOnItsWay = () => (
  <Box
    aria-label="Wird geladen"
    // Most answers are faster than this delay: then nothing flickers.
    sx={{ "@keyframes appear": { from: { opacity: 0 } }, animation: "appear 200ms 300ms backwards" }}
  >
    <SectionCard>
      <Skeleton width="40%" />
      <Skeleton height={36} />
      <Skeleton width="70%" />
    </SectionCard>
  </Box>
);

/** How long a card takes no taps after it came or moved: the finger was aiming
 *  at what was there before, and one tap books a feeding. */
const HOLD_MS = 600;

/** The place of a card. It keeps the height the card had: when a list gets
 *  shorter by itself, what is below stays under the finger. And when the card
 *  has just come, moved or changed its size, no tap reaches it for a moment. */
const Place = ({ children }: { children: ReactNode }) => {
  const box = useRef<HTMLDivElement>(null);
  const known = useRef([0, 0, 0, 0]); // width, left, top on the page, height
  const release = useRef(0);
  const early = useRef(false); // the finger came down while no tap was taken

  const look = useCallback(() => {
    const { current: element } = box;
    if (!element) return;
    // Turned around, the lines break elsewhere: that height says nothing.
    if (element.getBoundingClientRect().width !== known.current[0]) element.style.minHeight = "";
    const { width, left, top, height } = element.getBoundingClientRect();
    element.style.minHeight = `${height}px`;
    const now = [width, left, top + window.scrollY, height];
    const same = now.every((value, index) => Math.abs(value - (known.current[index] ?? 0)) < 1);
    known.current = now;
    if (same) return;
    // Only for fingers and mice: keyboard and screen reader go on.
    element.style.pointerEvents = "none";
    window.clearTimeout(release.current);
    release.current = window.setTimeout(() => (element.style.pointerEvents = ""), HOLD_MS);
  }, []);
  useLayoutEffect(look); // before the new place is drawn

  useEffect(() => {
    const onDown = () => {
      early.current = box.current?.style.pointerEvents === "none";
    };
    window.addEventListener("resize", look);
    window.addEventListener("pointerdown", onDown, true);
    return () => {
      window.removeEventListener("resize", look);
      window.removeEventListener("pointerdown", onDown, true);
      window.clearTimeout(release.current);
    };
  }, [look]);

  /** A tap that began in that time and ends after it. Keys have no `detail`. */
  const dropEarly = (event: MouseEvent) => {
    if (!early.current || event.detail === 0) return;
    event.preventDefault();
    event.stopPropagation();
  };

  return (
    <Box ref={box} onClickCapture={dropEarly} sx={{ display: "grid", gridTemplateColumns: "minmax(0, 1fr)" }}>
      {children}
    </Box>
  );
};

/** Cards below each other, in their order. A card that is on screen never
 *  moves because of a late answer: each appears once all above it are settled.
 *  One that takes too long does not hold up the others and comes at the end,
 *  except those with a `waiting`, which have their place in any case. A card
 *  that has been shown stays until the page is left, even when it has nothing
 *  to say any more. */
const CardColumn = ({ cards }: { cards: ColumnCard[] }) => {
  const [placed, setPlaced] = useState<string[]>([]);
  const [patient, setPatient] = useState(true);

  const order = [...placed];
  for (const { id, wanted, settled, waiting } of cards) {
    if (order.includes(id)) continue;
    if (wanted) order.push(id);
    else if (!settled && (waiting || patient)) break;
  }
  if (order.length > placed.length) setPlaced(order);

  const missing = cards.filter(({ id, waiting }) => waiting && !order.includes(id));
  const free = missing.length === 0;
  useEffect(() => {
    if (!free) return;
    const timer = window.setTimeout(() => setPatient(false), PATIENCE_MS);
    return () => window.clearTimeout(timer);
  }, [free]);

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 2, minWidth: 0 }}>
      {order.map((id) => (
        <Place key={id}>{cards.find((card) => card.id === id)?.card}</Place>
      ))}
      {missing.map(({ id, waiting }) => (
        <Box key={id}>{waiting}</Box>
      ))}
      {free && cards.some(({ id, settled }) => !settled && !order.includes(id)) && <CardOnItsWay />}
    </Box>
  );
};

export default CardColumn;
