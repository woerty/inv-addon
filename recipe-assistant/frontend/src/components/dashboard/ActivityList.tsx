import { useMemo, useState } from "react";
import { Box, Button, Typography } from "@mui/material";
import HistoryIcon from "@mui/icons-material/History";
import type { ActivityEntry } from "../../types";
import { formatNearDay, formatTime, toDate } from "../../utils/format";
import SectionCard from "../common/SectionCard";
import { ACTIONS } from "../today/ActivityCard";

const FIRST = 8;
const STEP = 25;

/** "entnommen · 3 → 2" */
const whatHappened = ({ action, quantity_before: before, quantity_after: after }: ActivityEntry): string =>
  [ACTIONS[action] ?? "geändert", before !== null && after !== null && before !== after && `${before} → ${after}`]
    .filter(Boolean)
    .join(" · ");

/** The latest changes to the stock, by day, the newest first. */
const ActivityList = ({ entries }: { entries: ActivityEntry[] }) => {
  const [shown, setShown] = useState(FIRST);
  const days = useMemo(() => {
    const byDay = new Map<string, ActivityEntry[]>();
    for (const entry of entries.slice(0, shown)) {
      const day = toDate(entry.timestamp).toDateString();
      byDay.set(day, [...(byDay.get(day) ?? []), entry]);
    }
    return [...byDay];
  }, [entries, shown]);

  return (
    <SectionCard title="Letzte Bewegungen" icon={<HistoryIcon />}>
      {entries.length === 0 && (
        <Typography variant="body2" color="text.secondary">
          Noch nichts eingebucht oder entnommen
        </Typography>
      )}
      {days.map(([day, ofDay]) => (
        <Box key={day} component="section" sx={{ "& + &": { mt: 1.5 } }}>
          <Typography variant="body2" color="text.secondary" component="h3" sx={{ fontWeight: 600 }}>
            {formatNearDay(ofDay[0]?.timestamp)}
          </Typography>
          {ofDay.map((entry, index) => (
            <Box key={index} sx={{ display: "flex", alignItems: "baseline", gap: 1.5, py: 0.5 }}>
              <Typography variant="body2" color="text.secondary" sx={{ width: 40, flexShrink: 0 }}>
                {formatTime(entry.timestamp)}
              </Typography>
              {/* Beside each other where there is room, else below. */}
              <Box sx={{ flex: 1, minWidth: 0, display: { sm: "flex" }, alignItems: "baseline", gap: 1.5 }}>
                <Typography sx={{ flex: 1, minWidth: 0, overflowWrap: "anywhere", lineHeight: 1.3 }}>
                  {entry.product_name}
                </Typography>
                <Typography variant="body2" color="text.secondary" sx={{ flexShrink: 0 }}>
                  {whatHappened(entry)}
                </Typography>
              </Box>
            </Box>
          ))}
        </Box>
      ))}
      {shown < entries.length && (
        <Button onClick={() => setShown(shown + STEP)} sx={{ minHeight: 44, mt: 1 }}>
          Ältere anzeigen
        </Button>
      )}
    </SectionCard>
  );
};

export default ActivityList;
