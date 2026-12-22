import { Box, Button, Typography } from "@mui/material";
import RestaurantIcon from "@mui/icons-material/Restaurant";
import { Link } from "react-router-dom";
import type { Person, PlanEntry } from "../../types";
import PersonDot from "../planner/PersonDot";
import { personColors, SLOTS, SLOT_LABELS } from "../planner/plannerUtils";
import TodayCard, { NotLoaded } from "./TodayCard";

export interface DayPlan {
  entries: PlanEntry[];
  persons: Person[];
}

type EntryProps = { entry: PlanEntry; persons: Person[]; colors: Record<number, string> };

const Entry = ({ entry, persons, colors }: EntryProps) => (
  <Box sx={{ display: "flex", alignItems: "flex-start", gap: 1.5, py: 0.5 }}>
    <Box sx={{ flex: 1, minWidth: 0 }}>
      <Typography sx={{ fontWeight: 600, lineHeight: 1.35, overflowWrap: "anywhere", hyphens: "auto" }}>
        {entry.title}
      </Typography>
      {(entry.proposed || entry.note) && (
        <Typography variant="body2" color="text.secondary" sx={{ overflowWrap: "anywhere" }}>
          {entry.proposed && (
            <Box component="span" sx={{ color: "secondary.main" }}>
              Vorschlag{entry.note && " · "}
            </Box>
          )}
          {entry.note}
        </Typography>
      )}
    </Box>
    <Box sx={{ display: "flex", gap: 0.5, pt: "1px" }}>
      {persons
        .filter((person) => entry.person_ids.includes(person.id))
        .map((person) => (
          <PersonDot key={person.id} name={person.name} color={colors[person.id] ?? "text.secondary"} size={20} />
        ))}
    </Box>
  </Box>
);

/** What there is to eat today, meal by meal. */
const TodayMeals = ({
  plan,
  failed,
  onRetry,
}: {
  /** null: not known. */
  plan: DayPlan | null;
  failed: boolean;
  onRetry: () => Promise<unknown>;
}) => {
  const colors = plan ? personColors(plan.persons) : {};
  return (
    <TodayCard
      title="Heute auf dem Plan"
      icon={<RestaurantIcon />}
      to="/essen"
      titleOnly={plan?.entries.length === 0}
      outdated={failed && plan !== null}
      onRetry={onRetry}
    >
      {plan === null && <NotLoaded onRetry={onRetry} />}
      {plan?.entries.length === 0 && (
        <Box sx={{ display: "flex", alignItems: "center", gap: 1.5 }}>
          <Typography color="text.secondary" sx={{ flex: 1 }}>
            Heute ist nichts geplant
          </Typography>
          <Button variant="outlined" component={Link} to="/essen" sx={{ minHeight: 44 }}>
            Planen
          </Button>
        </Box>
      )}
      {plan &&
        SLOTS.map((slot) => ({ slot, entries: plan.entries.filter((entry) => entry.slot === slot) }))
          .filter(({ entries }) => entries.length > 0)
          .map(({ slot, entries }, index) => (
            <Box
              key={slot}
              sx={{
                display: "grid",
                gridTemplateColumns: { xs: "minmax(0, 1fr)", sm: "88px minmax(0, 1fr)" },
                columnGap: 1.5,
                ...(index > 0 && { borderTop: 1, borderColor: "divider", mt: 0.75, pt: 0.75 }),
              }}
            >
              <Typography variant="body2" color="text.secondary" sx={{ pt: { sm: "6px" } }}>
                {SLOT_LABELS[slot]}
              </Typography>
              <Box sx={{ minWidth: 0 }}>
                {entries.map((entry) => (
                  <Entry key={entry.id} entry={entry} persons={plan.persons} colors={colors} />
                ))}
              </Box>
            </Box>
          ))}
    </TodayCard>
  );
};

export default TodayMeals;
