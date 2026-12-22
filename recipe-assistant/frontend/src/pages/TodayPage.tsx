import { useCallback } from "react";
import { Box, Button, Typography, useMediaQuery } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import PetsIcon from "@mui/icons-material/Pets";
import QrCodeScannerIcon from "@mui/icons-material/QrCodeScanner";
import RestaurantIcon from "@mui/icons-material/Restaurant";
import { Link } from "react-router-dom";
import { getAssistantStatus, getDashboardSummary, getPersons, getPlan } from "../api/client";
import PageBody from "../components/layout/PageBody";
import { toISO } from "../components/planner/plannerUtils";
import { useRegisterRefresh } from "../components/RefreshProvider";
import ActivityCard from "../components/today/ActivityCard";
import AskCard from "../components/today/AskCard";
import CardColumn, { type ColumnCard } from "../components/today/CardColumn";
import CatsCard from "../components/today/CatsCard";
import DeliveryCard from "../components/today/DeliveryCard";
import GroomerCard from "../components/today/GroomerCard";
import LowStockCard from "../components/today/LowStockCard";
import PinnedCard from "../components/today/PinnedCard";
import { WaitingCard } from "../components/today/TodayCard";
import TodayMeals, { type DayPlan } from "../components/today/TodayMeals";
import { useCats } from "../hooks/useCats";
import { useDelivery } from "../hooks/useDelivery";
import { loadGroomerQuietly, useGroomerStatus } from "../hooks/useGroomer";
import { FIRST_LIMIT_MS, REREAD_MS, useRead } from "../hooks/useRead";
import { useNow, useWhileVisible } from "../hooks/whileVisible";
import { SCAN_PATH } from "../routes";
import { formatLongDay } from "../utils/format";

/** Of the summary only stock and log are shown, which don't depend on the days. */
const readStock = () => getDashboardSummary(7);

/** The start page: what there is to eat, whether the cats were fed, when the
 *  delivery comes, what runs low. Each card is read by itself and fails by
 *  itself; one without anything to say is left out, except plan and cats. */
const TodayPage = () => {
  const theme = useTheme();
  const wide = useMediaQuery(theme.breakpoints.up("md"), { noSsr: true });
  const now = useNow();
  const day = toISO(now);

  const readPlan = useCallback(async (): Promise<DayPlan> => {
    const [entries, persons] = await Promise.all([getPlan(day, day), getPersons()]);
    return { entries, persons };
  }, [day]);
  const plan = useRead(readPlan, FIRST_LIMIT_MS);
  const cats = useCats(now);
  const delivery = useDelivery(now);
  const stock = useRead(readStock);
  const groomer = useGroomerStatus();
  const assistant = useRead(getAssistantStatus);

  // The frame reads it when a page opens; here it also stays open.
  useWhileVisible(loadGroomerQuietly, REREAD_MS);

  // Cart and groomer are reloaded by the frame.
  const { load: loadPlan } = plan;
  const { load: loadStock } = stock;
  const { refresh: loadCats } = cats;
  const { refresh: loadOrders } = delivery;
  useRegisterRefresh(
    useCallback(
      () => Promise.all([loadPlan(), loadCats(), loadOrders(), loadStock()]),
      [loadPlan, loadCats, loadOrders, loadStock]
    )
  );

  const planKnown = plan.data !== null || plan.failed;
  const catsKnown = cats.status !== null || cats.error !== null;
  // Always there, and always first: they are what the page is opened for.
  const main: ColumnCard[] = [
    {
      id: "plan",
      wanted: planKnown,
      settled: planKnown,
      card: <TodayMeals plan={plan.data} failed={plan.failed} onRetry={loadPlan} />,
      waiting: <WaitingCard title="Heute auf dem Plan" icon={<RestaurantIcon />} />,
    },
    {
      id: "cats",
      wanted: catsKnown,
      settled: catsKnown,
      card: <CatsCard cats={cats} />,
      waiting: <WaitingCard title="Katzen" icon={<PetsIcon />} />,
    },
  ];

  // Three cards from one answer: when it is missing or old, the first says so.
  const { low_stock: low = [], pinned_products: pinned = [], recent_activity: activity = [] } = stock.data ?? {};
  const stockKnown = stock.data !== null || stock.failed;
  const first = stock.data === null || low.length > 0 ? "low" : pinned.length > 0 ? "pinned" : "activity";
  const side: ColumnCard[] = [
    {
      id: "assistant",
      wanted: assistant.data?.available === true, // there is a key
      settled: assistant.data !== null || assistant.failed,
      card: <AskCard />,
    },
    {
      id: "delivery",
      wanted: delivery.wanted,
      settled: delivery.settled,
      card: <DeliveryCard delivery={delivery} now={now} />,
    },
    {
      id: "low",
      wanted: low.length > 0 || (stock.data === null && stock.failed),
      settled: stockKnown,
      card: (
        <LowStockCard
          items={stock.data && low}
          outdated={stock.data !== null && stock.failed && first === "low"}
          onRetry={loadStock}
        />
      ),
    },
    {
      id: "groomer",
      wanted: (groomer.status?.open ?? 0) > 0 || (groomer.status === null && groomer.error !== null),
      settled: groomer.status !== null || groomer.error !== null,
      card: <GroomerCard groomer={groomer} />,
    },
    {
      id: "pinned",
      wanted: pinned.length > 0,
      settled: stockKnown,
      card: <PinnedCard products={pinned} outdated={stock.failed && first === "pinned"} onRetry={loadStock} />,
    },
    {
      id: "activity",
      wanted: activity.length > 0,
      settled: stockKnown,
      card: <ActivityCard entries={activity} outdated={stock.failed && first === "activity"} onRetry={loadStock} />,
    },
  ];
  const columns = wide ? [main, side] : [[...main, ...side]];

  return (
    <PageBody>
      <Box sx={{ display: "flex", alignItems: "center", gap: 1, mb: 2 }}>
        <Typography variant="h5" component="h2" sx={{ flex: 1, minWidth: 0, fontSize: { xs: "1.25rem", md: "1.5rem" } }}>
          {formatLongDay(now)}
        </Typography>
        <Button
          variant="contained"
          component={Link}
          to={SCAN_PATH}
          aria-label="Scannen"
          sx={{ minWidth: 48, minHeight: 48, px: { xs: 0, md: 2 }, gap: 1, flexShrink: 0 }}
        >
          <QrCodeScannerIcon />
          <Box component="span" sx={{ display: { xs: "none", md: "inline" } }}>
            Scannen
          </Box>
        </Button>
      </Box>
      <Box
        // Another day, or another layout: the cards find their places anew.
        key={`${day} ${columns.length}`}
        sx={{
          display: "grid",
          gridTemplateColumns: { xs: "minmax(0, 1fr)", md: "repeat(2, minmax(0, 1fr))" },
          gap: 2,
          alignItems: "start",
        }}
      >
        {columns.map((cards, index) => (
          <CardColumn key={index} cards={cards} />
        ))}
      </Box>
    </PageBody>
  );
};

export default TodayPage;
