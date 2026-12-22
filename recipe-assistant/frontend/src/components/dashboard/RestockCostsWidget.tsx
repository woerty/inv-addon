import { Box, Typography } from "@mui/material";
import EuroIcon from "@mui/icons-material/Euro";
import { BarChart, Bar, XAxis, YAxis, Tooltip, ResponsiveContainer } from "recharts";
import { chartColors } from "../../theme";
import type { RestockCosts } from "../../types";
import { formatPrice } from "../../utils/format";
import SectionCard from "../common/SectionCard";
import { useChartTheme } from "./useChartTheme";

interface Props {
  costs: RestockCosts;
}

export default function RestockCostsWidget({ costs }: Props) {
  const ct = useChartTheme();
  const diff = costs.previous_period_cents > 0
    ? Math.round((costs.total_cents - costs.previous_period_cents) / costs.previous_period_cents * 100)
    : 0;

  const chartData = costs.weekly.map((w) => ({ week: w.week, euro: w.cents / 100 }));

  return (
    <SectionCard title="Nachkauf-Kosten" icon={<EuroIcon />}>
      <Box sx={{ textAlign: "center", mb: 1 }}>
        <Typography variant="h5" fontWeight={700}>
          {formatPrice(costs.total_cents)}
        </Typography>
        {diff !== 0 && (
          <Typography variant="caption" color={diff < 0 ? "success.main" : "error.main"}>
            {diff > 0 ? "↑" : "↓"} {Math.abs(diff)} % gegenüber dem Zeitraum davor
          </Typography>
        )}
      </Box>
      {chartData.length > 0 && (
        <ResponsiveContainer width="100%" height={120}>
          <BarChart data={chartData}>
            <XAxis dataKey="week" tick={{ fontSize: 10, fill: ct.tickFill }} axisLine={{ stroke: ct.lineStroke }} tickLine={{ stroke: ct.lineStroke }} />
            <YAxis tick={{ fontSize: 10, fill: ct.tickFill }} axisLine={{ stroke: ct.lineStroke }} tickLine={{ stroke: ct.lineStroke }} />
            <Tooltip {...ct.tooltip} cursor={{ fill: ct.lineStroke }} formatter={(v) => formatPrice(Number(v ?? 0) * 100)} />
            <Bar dataKey="euro" name="Kosten" fill={chartColors[0]} radius={[3, 3, 0, 0]} />
          </BarChart>
        </ResponsiveContainer>
      )}
    </SectionCard>
  );
}
