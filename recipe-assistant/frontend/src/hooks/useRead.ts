import { useCallback, useRef, useState } from "react";
import { noAnswer, withLimit } from "./sharedData";
import { useOnLook, useWhileVisible } from "./whileVisible";

/** Our own backend answers in a moment; who waits longer than this is told so. */
export const OWN_LIMIT_MS = 15_000;
/** The same for the first read of a card that others wait for. */
export const FIRST_LIMIT_MS = 5_000;
/** A page that stays open reads our own backend again this often. */
export const REREAD_MS = 5 * 60_000;

/** What one card shows, read by itself so that the others don't depend on it:
 *  when the page opens or comes back to the front, and every few minutes. For
 *  our own backend; Picnic's answers are shared (hooks/sharedData.ts).
 *
 *  `read` must be stable; another one is another question, and what the last
 *  one answered is dropped. After a failure what was known stays. `firstLimit`
 *  is how long the first answer to a question may take. */
export function useRead<T>(read: () => Promise<T>, firstLimit = OWN_LIMIT_MS) {
  const [known, setKnown] = useState<{ read: () => Promise<T>; data: T | null; failed: boolean }>({
    read,
    data: null,
    failed: false,
  });
  const newest = useRef(0);
  const answered = useRef<(() => Promise<T>) | null>(null);

  const load = useCallback(async (): Promise<void> => {
    const turn = ++newest.current;
    const limit = answered.current === read ? OWN_LIMIT_MS : firstLimit;
    const answer = await withLimit(read(), limit, noAnswer()).then(
      (data) => ({ data, failed: false }),
      () => ({ data: null, failed: true })
    );
    if (turn !== newest.current) return;
    answered.current = read;
    setKnown((before) => ({
      read,
      data: answer.data ?? (before.read === read ? before.data : null),
      failed: answer.failed,
    }));
  }, [read, firstLimit]);
  useOnLook(load);
  useWhileVisible(load, REREAD_MS);

  const current = known.read === read;
  return { data: current ? known.data : null, failed: current && known.failed, load };
}
