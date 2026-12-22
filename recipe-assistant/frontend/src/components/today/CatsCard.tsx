import { useState } from "react";
import { Box, Button, Typography } from "@mui/material";
import PetsIcon from "@mui/icons-material/Pets";
import { Link } from "react-router-dom";
import type { useCats } from "../../hooks/useCats";
import type { CatFeeding } from "../../types";
import { formatPortion, relativeTime } from "../../utils/format";
import FeedButtons, { FeedingNote } from "../cats/FeedButtons";
import TodayCard, { NotLoaded } from "./TodayCard";

/** Two lines, whether both are needed or not: the buttons below stay where
 *  they are when another kind of food joins the list. */
const TWO_LINES = { lineHeight: 1.45, minHeight: "2.9em" } as const;

const Fed = ({ last, today }: { last: CatFeeding | null; today: string }) => (
  <Box sx={{ mb: 1 }}>
    <Typography variant="h6" component="p" noWrap sx={{ lineHeight: 1.35 }}>
      {last ? `Zuletzt ${relativeTime(last.fed_at)}` : "Noch nichts eingetragen"}
    </Typography>
    <Typography noWrap>{last && formatPortion(last.amount, last.unit, last.food)}</Typography>
    <Typography variant="body2" color="text.secondary" sx={{ ...TWO_LINES, mt: 0.5 }}>
      {today}
    </Typography>
  </Box>
);

/** When the cats were fed, and the buttons to enter the next feeding. */
const CatsCard = ({ cats }: { cats: ReturnType<typeof useCats> }) => {
  const { status, today, error, locked, feed, refresh } = cats;
  const [foodId, setFoodId] = useState<number | null>(null);
  const food = status?.foods.find((kind) => kind.id === foodId) ?? status?.foods[0];
  return (
    <TodayCard
      title="Katzen"
      icon={<PetsIcon />}
      to="/katzen"
      titleOnly
      outdated={error !== null && status !== null}
      onRetry={refresh}
    >
      {status === null && <NotLoaded onRetry={refresh} />}
      {status && <Fed last={status.last} today={today} />}
      {status && food && (
        <>
          <FeedButtons
            foods={status.foods}
            food={food}
            onFood={setFoodId}
            onFeed={(amount) => void feed({ food, amount })}
            locked={locked}
          />
          <Box sx={{ mb: -1 }}>
            <FeedingNote
              cats={cats}
              idle={
                <Button component={Link} to="/katzen" size="small" color="inherit" sx={{ minHeight: 44, ml: -0.5, color: "text.secondary" }}>
                  Andere Menge oder Zeit
                </Button>
              }
            />
          </Box>
        </>
      )}
      {status && !food && (
        <Button variant="outlined" component={Link} to="/katzen" sx={{ minHeight: 44 }}>
          Futtersorte anlegen
        </Button>
      )}
    </TodayCard>
  );
};

export default CatsCard;
