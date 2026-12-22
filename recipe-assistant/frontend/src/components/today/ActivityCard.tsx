import HistoryIcon from "@mui/icons-material/History";
import type { ActivityEntry } from "../../types";
import { relativeTime } from "../../utils/format";
import TodayCard, { Line } from "./TodayCard";

const SHOWN = 5;

/** What happened to the stock, by the action in the log. */
export const ACTIONS: Record<string, string> = {
  add: "eingebucht",
  "scan-in": "eingebucht",
  "create-custom": "angelegt",
  import: "geliefert",
  restock_auto: "in den Korb",
  remove: "entnommen",
  "scan-out": "entnommen",
  delete: "gelöscht",
  update: "geändert",
};

type Props = { entries: ActivityEntry[]; outdated: boolean; onRetry: () => Promise<unknown> };

/** The last changes to the stock. */
const ActivityCard = ({ entries, outdated, onRetry }: Props) => (
  <TodayCard title="Zuletzt" icon={<HistoryIcon />} to="/vorrat/auswertung" outdated={outdated} onRetry={onRetry}>
    {entries.slice(0, SHOWN).map(({ product_name, action, timestamp }, index) => (
      <Line
        key={index}
        name={product_name}
        value={[ACTIONS[action], relativeTime(timestamp)].filter(Boolean).join(" · ")}
      />
    ))}
  </TodayCard>
);

export default ActivityCard;
