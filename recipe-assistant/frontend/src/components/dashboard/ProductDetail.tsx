import { Box, IconButton, Typography } from "@mui/material";
import CloseIcon from "@mui/icons-material/Close";
import { LineChart, Line, XAxis, YAxis, CartesianGrid, ReferenceLine, Tooltip, ResponsiveContainer } from "recharts";
import InsightsIcon from "@mui/icons-material/Insights";
import { chartColors } from "../../theme";
import type { DashboardProductDetail } from "../../types";
import { formatDate, formatDayMonth, formatFraction, formatPrice, formatTime } from "../../utils/format";
import SectionCard from "../common/SectionCard";
import { useChartTheme } from "./useChartTheme";

interface Props {
  detail: DashboardProductDetail;
  onClose: () => void;
}

export default function ProductDetail({ detail, onClose }: Props) {
  const ct = useChartTheme();
  const chartData = detail.history.map((h) => ({
    time: new Date(h.timestamp).getTime(),
    quantity: h.quantity_after,
  }));

  return (
    <SectionCard
      title="Verlauf eines Artikels"
      icon={<InsightsIcon />}
      action={
        <IconButton onClick={onClose} size="small" aria-label="Schließen">
          <CloseIcon />
        </IconButton>
      }
    >
      <Typography variant="h6">{detail.name}</Typography>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
        Aktuell: {detail.current_quantity}
        {" · "}Verbrauch: ~{formatFraction(detail.stats.avg_per_week)}×/Woche
        {detail.stats.estimated_days_remaining !== null && (
          <> · Reicht noch ~{formatFraction(detail.stats.estimated_days_remaining)} Tage</>
        )}
      </Typography>

      {chartData.length > 0 ? (
        <ResponsiveContainer width="100%" height={250}>
          <LineChart data={chartData}>
            <CartesianGrid strokeDasharray="3 3" stroke={ct.lineStroke} />
            <XAxis
              dataKey="time"
              type="number"
              scale="time"
              domain={["dataMin", "dataMax"]}
              tickFormatter={(ts: number) => formatDayMonth(new Date(ts))}
              tick={{ fontSize: 11, fill: ct.tickFill }}
              axisLine={{ stroke: ct.lineStroke }}
              tickLine={{ stroke: ct.lineStroke }}
            />
            <YAxis
              tick={{ fontSize: 11, fill: ct.tickFill }}
              axisLine={{ stroke: ct.lineStroke }}
              tickLine={{ stroke: ct.lineStroke }}
            />
            <Tooltip
              {...ct.tooltip}
              labelFormatter={(ts) => {
                const moment = new Date(Number(ts));
                return `${formatDate(moment)}, ${formatTime(moment)}`;
              }}
            />
            <Line type="stepAfter" dataKey="quantity" name="Bestand" stroke={chartColors[0]} strokeWidth={2} dot={{ r: 3 }} />
            {detail.min_quantity !== null && (
              <ReferenceLine y={detail.min_quantity} stroke={ct.warnStroke} strokeDasharray="6 3" label={{ value: "Mindestmenge", position: "insideTopLeft", fill: ct.tickFill, fontSize: 11 }} />
            )}
          </LineChart>
        </ResponsiveContainer>
      ) : (
        <Typography variant="body2" color="text.secondary">Keine Verlaufsdaten</Typography>
      )}

      <Box sx={{ display: "flex", gap: { xs: 2, sm: 3 }, mt: 2, pt: 1, borderTop: 1, borderColor: "divider", justifyContent: "center" }}>
        <Box sx={{ textAlign: "center" }}>
          <Typography variant="h6">{detail.stats.total_consumed}</Typography>
          <Typography variant="caption" color="text.secondary">Verbraucht</Typography>
        </Box>
        <Box sx={{ textAlign: "center" }}>
          <Typography variant="h6">{formatFraction(detail.stats.avg_per_week)}/W</Typography>
          <Typography variant="caption" color="text.secondary">Ø Rate</Typography>
        </Box>
        <Box sx={{ textAlign: "center" }}>
          <Typography variant="h6">{detail.stats.times_restocked}×</Typography>
          <Typography variant="caption" color="text.secondary">Nachgekauft</Typography>
        </Box>
        <Box sx={{ textAlign: "center" }}>
          <Typography variant="h6">{formatPrice(detail.stats.total_cost_cents)}</Typography>
          <Typography variant="caption" color="text.secondary">Kosten</Typography>
        </Box>
      </Box>
    </SectionCard>
  );
}
