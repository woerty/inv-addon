import { useCallback, useState } from "react";
import { Box, ToggleButton, ToggleButtonGroup } from "@mui/material";
import { getActivity } from "../api/client";
import ErrorState from "../components/common/ErrorState";
import LoadingState from "../components/common/LoadingState";
import ActivityList from "../components/dashboard/ActivityList";
import CategoryBreakdown from "../components/dashboard/CategoryBreakdown";
import ConsumptionTrend from "../components/dashboard/ConsumptionTrend";
import ProductDetail from "../components/dashboard/ProductDetail";
import RestockCostsWidget from "../components/dashboard/RestockCostsWidget";
import StorageLocations from "../components/dashboard/StorageLocations";
import TopConsumers from "../components/dashboard/TopConsumers";
import PageBody from "../components/layout/PageBody";
import { useRegisterRefresh } from "../components/RefreshProvider";
import { useDashboard, useProductDetail } from "../hooks/useDashboard";
import { useRead } from "../hooks/useRead";

const RANGES = [7, 30, 90];

const readActivity = () => getActivity();

/** What came and went last, then consumption, categories, costs and places of
 *  the last days. */
const StockAnalysisPage = () => {
  const [days, setDays] = useState(30);
  const { data, error, refetch } = useDashboard(days);
  const product = useProductDetail();
  const activity = useRead(readActivity);
  const { load: loadActivity } = activity;
  // Shown together: nothing moves once there is something to tap.
  const settled = (data !== null || error !== null) && (activity.data !== null || activity.failed);
  useRegisterRefresh(useCallback(() => Promise.all([refetch(), loadActivity()]), [refetch, loadActivity]));

  if (!settled) {
    return (
      <PageBody>
        <LoadingState />
      </PageBody>
    );
  }

  return (
    <PageBody>
      {activity.failed && (
        <Box sx={{ mb: 2 }}>
          <ErrorState message="Die letzten Bewegungen ließen sich nicht laden." onRetry={loadActivity} />
        </Box>
      )}
      {activity.data && <ActivityList entries={activity.data} />}

      <Box sx={{ display: "flex", justifyContent: "flex-end", my: 2 }}>
        <ToggleButtonGroup
          value={days}
          exclusive
          onChange={(_, next) => next !== null && setDays(next)}
          size="small"
          aria-label="Zeitraum"
        >
          {RANGES.map((range) => (
            <ToggleButton key={range} value={range} aria-label={`${range} Tage`} sx={{ minWidth: 52, minHeight: 44 }}>
              {range}T
            </ToggleButton>
          ))}
        </ToggleButtonGroup>
      </Box>

      {/* With data on screen: what is shown is older than asked for. */}
      {error && (
        <Box sx={{ mb: 2 }}>
          <ErrorState message={error} onRetry={refetch} />
        </Box>
      )}
      {data && (
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: { xs: "minmax(0, 1fr)", md: "repeat(2, minmax(0, 1fr))" },
            gap: 2,
          }}
        >
          <Box sx={{ gridColumn: { md: "1 / -1" } }}>
            <ConsumptionTrend trend={data.consumption_trend} />
          </Box>
          <TopConsumers consumers={data.top_consumers} onSelect={(barcode) => product.fetch(barcode, days)} />
          <CategoryBreakdown categories={data.categories} />
          <RestockCostsWidget costs={data.restock_costs} />
          <StorageLocations locations={data.storage_locations} />
          {product.error && (
            <Box sx={{ gridColumn: "1 / -1" }}>
              <ErrorState message={product.error} />
            </Box>
          )}
          {product.data && (
            <Box sx={{ gridColumn: "1 / -1" }}>
              <ProductDetail detail={product.data} onClose={product.close} />
            </Box>
          )}
        </Box>
      )}
    </PageBody>
  );
};

export default StockAnalysisPage;
