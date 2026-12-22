import { useEffect, useState } from "react";
import { Box, Chip, IconButton, TextField } from "@mui/material";
import DateRangeIcon from "@mui/icons-material/DateRange";
import { useSearchParams } from "react-router-dom";
import { FULL_PAGE } from "../../components/common/ActionBar";
import PageBody from "../../components/layout/PageBody";
import NeedsPanel from "../../components/planner/NeedsPanel";
import { addDays, mondayOf, today, toISO } from "../../components/planner/plannerUtils";
import { formatDayMonth, toDate } from "../../utils/format";

/** A day from the address ("2026-12-21"), or null when it is none. */
const readDay = (value: string | null): string | null =>
  value && /^\d{4}-\d{2}-\d{2}$/.test(value) && toISO(toDate(value)) === value ? value : null;

/** Drawn 32 px high, 44 px to tap. */
const TAP = { "&::after": { content: '""', position: "absolute", inset: "-6px 0" } } as const;

interface Range {
  start: string;
  end: string;
}

/** Any days: written into the fields first, counted once they make sense. */
const OtherDays = ({ range, locked, onPick }: { range: Range; locked: boolean; onPick: (range: Range) => void }) => {
  const [draft, setDraft] = useState(range);
  useEffect(() => setDraft(range), [range.start, range.end]);
  const change = (part: Partial<Range>) => {
    const next = { ...draft, ...part };
    setDraft(next);
    if (next.start && next.end && next.start <= next.end) onPick(next);
  };
  const field = { size: "small", type: "date", disabled: locked, sx: { flex: 1, maxWidth: 200 } } as const;
  return (
    <Box sx={{ display: "flex", gap: 1.5, mt: 2 }}>
      <TextField
        {...field}
        label="von"
        value={draft.start}
        onChange={(e) => change({ start: e.target.value })}
        slotProps={{ inputLabel: { shrink: true } }}
      />
      <TextField
        {...field}
        label="bis"
        value={draft.end}
        error={draft.end < draft.start}
        onChange={(e) => change({ end: e.target.value })}
        slotProps={{ inputLabel: { shrink: true } }}
      />
    </Box>
  );
};

/** What the week plan needs bought: `/einkauf?von=2026-12-21&bis=2026-12-27`,
 *  without dates from today to the end of the week. */
const NeedsPage = () => {
  const [params, setParams] = useSearchParams();
  const [choosing, setChoosing] = useState(false);
  const now = today();
  const monday = mondayOf(now);
  // Nothing to buy for days gone by: this week counts from today.
  const usual: (Range & { label: string })[] = [
    { label: "Diese Woche", start: now, end: addDays(monday, 6) },
    { label: "Nächste Woche", start: addDays(monday, 7), end: addDays(monday, 13) },
    { label: "Beide", start: now, end: addDays(monday, 13) },
  ];
  const start = readDay(params.get("von")) ?? now;
  const wanted = readDay(params.get("bis"));
  const end = wanted && wanted >= start ? wanted : addDays(mondayOf(start), 6);
  const pick = (range: Range) => setParams({ von: range.start, bis: range.end }, { replace: true });
  const other = !usual.some((range) => range.start === start && range.end === end);

  return (
    <PageBody>
      <Box sx={FULL_PAGE}>
        <NeedsPanel
          start={start}
          end={end}
          range={(locked) => (
            <Box sx={{ mb: 1 }}>
              <Box sx={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 1 }}>
                {usual.map((range) => {
                  const chosen = range.start === start && range.end === end;
                  return (
                    <Chip
                      key={range.label}
                      label={range.label}
                      color={chosen ? "primary" : "default"}
                      variant={chosen ? "filled" : "outlined"}
                      aria-pressed={chosen}
                      disabled={locked}
                      onClick={() => {
                        setChoosing(false);
                        pick(range);
                      }}
                      sx={TAP}
                    />
                  );
                })}
                {other && <Chip label={`${formatDayMonth(start)} – ${formatDayMonth(end)}`} color="primary" />}
                <IconButton
                  aria-label="Andere Tage"
                  title="Andere Tage"
                  aria-expanded={choosing}
                  onClick={() => setChoosing((open) => !open)}
                  sx={{ width: 44, height: 44, ml: "auto" }}
                >
                  <DateRangeIcon />
                </IconButton>
              </Box>
              {choosing && <OtherDays range={{ start, end }} locked={locked} onPick={pick} />}
            </Box>
          )}
        />
      </Box>
    </PageBody>
  );
};

export default NeedsPage;
