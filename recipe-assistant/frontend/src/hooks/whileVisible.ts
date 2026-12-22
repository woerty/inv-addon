import { useCallback, useEffect, useState } from "react";

// A phone keeps the app open for days, a tablet shows it all day. What a page
// says is read again when somebody looks at it, and nothing while nobody does.

export const isVisible = (): boolean => document.visibilityState === "visible";

/** Runs `look` each time the app is brought back to the front. */
export function useOnReturn(look: () => unknown): void {
  useEffect(() => {
    const onVisibility = () => {
      if (isVisible()) void look();
    };
    document.addEventListener("visibilitychange", onVisibility);
    return () => document.removeEventListener("visibilitychange", onVisibility);
  }, [look]);
}

/** Runs `look` when the page opens, and each time the app is brought back. */
export function useOnLook(look: () => unknown): void {
  useEffect(() => {
    void look();
  }, [look]);
  useOnReturn(look);
}

/** Runs `look` every `ms` as long as the page is seen. */
export function useWhileVisible(look: () => unknown, ms: number): void {
  useEffect(() => {
    const timer = window.setInterval(() => {
      if (isVisible()) void look();
    }, ms);
    return () => window.clearInterval(timer);
  }, [look, ms]);
}

/** The time, twice a minute while the page is seen: "vor 5 min" grows, and
 *  the day changes. */
export function useNow(): Date {
  const [now, setNow] = useState(() => new Date());
  const tick = useCallback(() => setNow(new Date()), []);
  useOnReturn(tick);
  useWhileVisible(tick, 30_000);
  return now;
}
