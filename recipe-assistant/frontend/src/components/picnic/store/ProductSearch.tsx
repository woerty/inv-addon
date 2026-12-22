import { useEffect, useRef, useState, type ReactNode } from "react";
import { Box, InputAdornment, TextField } from "@mui/material";
import SearchIcon from "@mui/icons-material/Search";
import { usePicnicSearch } from "../../../hooks/usePicnic";
import type { PicnicSearchResult } from "../../../types";
import EmptyState from "../../common/EmptyState";
import ErrorState from "../../common/ErrorState";
import LoadingState from "../../common/LoadingState";

const DEBOUNCE_MS = 500;
const MIN_LENGTH = 2;

interface ProductSearchProps {
  initialQuery?: string;
  onQuery?: (query: string) => void;
  autoFocus?: boolean;
  children: (results: PicnicSearchResult[]) => ReactNode;
}

/** Search Picnic's range while typing; `children` shows what was found. */
export default function ProductSearch({ initialQuery = "", onQuery, autoFocus, children }: ProductSearchProps) {
  const { results, loading, error, search } = usePicnicSearch();
  const [query, setQuery] = useState(initialQuery);
  /** What was asked for last; each question costs Picnic a request. */
  const [asked, setAsked] = useState("");
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => () => clearTimeout(timer.current), []);

  const wanted = query.trim();
  const ask = (text: string) => {
    clearTimeout(timer.current);
    if (text.length < MIN_LENGTH) return;
    setAsked(text);
    void search(text);
  };
  useEffect(() => ask(initialQuery.trim()), []);

  const change = (value: string) => {
    setQuery(value);
    onQuery?.(value);
    clearTimeout(timer.current);
    const text = value.trim();
    if (text !== asked) timer.current = setTimeout(() => ask(text), DEBOUNCE_MS);
  };

  const waiting = loading || wanted !== asked;
  return (
    <>
      <TextField
        fullWidth
        type="search"
        placeholder="Bei Picnic suchen"
        autoFocus={autoFocus}
        value={query}
        onChange={(e) => change(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter" && waiting && !loading) ask(wanted);
        }}
        sx={{ mb: 2, "& .MuiInputBase-root": { height: 48 } }}
        slotProps={{
          htmlInput: { "aria-label": "Bei Picnic suchen", enterKeyHint: "search" },
          input: { startAdornment: <InputAdornment position="start"><SearchIcon /></InputAdornment> },
        }}
      />
      {wanted.length < MIN_LENGTH ? (
        <EmptyState icon={<SearchIcon />} title="Wonach suchst du?" text="Zum Beispiel „Hafermilch“ oder „Spaghetti“." />
      ) : waiting && results.length === 0 ? (
        <LoadingState />
      ) : error ? (
        <ErrorState message={error} onRetry={() => ask(wanted)} />
      ) : results.length === 0 ? (
        <EmptyState title="Nichts gefunden" />
      ) : (
        // The last results stay until the new ones are there.
        <Box sx={{ opacity: waiting ? 0.5 : 1 }}>{children(results)}</Box>
      )}
    </>
  );
}
