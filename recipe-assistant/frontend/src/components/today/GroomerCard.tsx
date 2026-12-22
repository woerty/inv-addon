import AutoFixHighIcon from "@mui/icons-material/AutoFixHigh";
import { Typography } from "@mui/material";
import type { useGroomerStatus } from "../../hooks/useGroomer";
import { loadGroomerQuietly } from "../../hooks/useGroomer";
import TodayCard, { NotLoaded } from "./TodayCard";

/** What the groomer could not settle by itself. */
const GroomerCard = ({ groomer: { status, error } }: { groomer: ReturnType<typeof useGroomerStatus> }) => (
  <TodayCard
    title="Zu prüfen"
    icon={<AutoFixHighIcon />}
    to="/pflege"
    outdated={error !== null && status !== null}
    onRetry={loadGroomerQuietly}
  >
    {status === null && <NotLoaded onRetry={loadGroomerQuietly} />}
    {status && (
      <Typography color={status.open > 0 ? undefined : "text.secondary"}>
        {status.open === 0
          ? "Nichts mehr anzusehen"
          : `${status.open === 1 ? "1 Punkt" : `${status.open} Punkte`} bitte ansehen`}
      </Typography>
    )}
  </TodayCard>
);

export default GroomerCard;
