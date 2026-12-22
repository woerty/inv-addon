import { useCallback, useEffect, useLayoutEffect, useRef, type RefObject } from "react";

/** From this near, scrolling down counts as "to the end". */
const NEAR_PX = 40;

const toEnd = () => window.scrollTo(0, document.documentElement.scrollHeight);

/** Keeps the end of the page in view while `content` grows, as long as the person
 *  is there. Whoever scrolls up stays where they are, until they come back to the
 *  end. Not before `active`. Returns "go to the end now". */
export function useStickToEnd(content: RefObject<HTMLElement | null>, active: boolean): () => void {
  const sticking = useRef(true);
  const stick = useCallback(() => {
    if (active && sticking.current) toEnd();
  }, [active]);
  useLayoutEffect(stick); // whatever was drawn, before it is seen

  useEffect(() => {
    if (!active) return;
    let last = window.scrollY;
    const onScroll = () => {
      const y = window.scrollY;
      const left = document.documentElement.scrollHeight - window.innerHeight - y;
      if (y < last) sticking.current = left < 2; // a page that got shorter also moves up
      else if (left < NEAR_PX) sticking.current = true;
      last = y;
    };
    window.addEventListener("scroll", onScroll, { passive: true });
    // The keyboard came or went, or the input got another line.
    window.addEventListener("resize", stick);
    window.visualViewport?.addEventListener("resize", stick);
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(stick);
    if (content.current) observer?.observe(content.current);
    return () => {
      window.removeEventListener("scroll", onScroll);
      window.removeEventListener("resize", stick);
      window.visualViewport?.removeEventListener("resize", stick);
      observer?.disconnect();
    };
  }, [active, stick, content]);

  return useCallback(() => {
    sticking.current = true;
    toEnd();
  }, []);
}
