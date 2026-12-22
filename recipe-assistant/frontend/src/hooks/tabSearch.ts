import { useEffect } from "react";
import { createKeptState } from "./keptState";

/** What the address of a tab's page said last after its "?". The tabs lead
 *  back to it, so a look at the neighbour doesn't lose the week looked at. */
export const tabSearch = createKeptState<Record<string, string>>({});

/** The page at `path` wants its query kept while the person is in its area. */
export function useKeepSearch(path: string, search: string): void {
  useEffect(() => {
    tabSearch.set((kept) => (kept[path] === search ? kept : { ...kept, [path]: search }));
  }, [path, search]);
}
