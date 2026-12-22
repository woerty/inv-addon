import { Typography } from "@mui/material";
import TrendingUpIcon from "@mui/icons-material/TrendingUp";
import { LineChart, Line, XAxis, YAxis, CartesianGrid, Tooltip, Legend, ResponsiveContainer } from "recharts";
import { chartColors } from "../../theme";
import type { ConsumptionTrend as TrendData } from "../../types";
import { formatDate, formatDayMonth, formatWeekday } from "../../utils/format";
import SectionCard from "../common/SectionCard";
import { useChartTheme } from "./useChartTheme";

interface Props {
  trend: TrendData;
}

export default function ConsumptionTrend({ trend }: Props) {
  const ct = useChartTheme();
  const chartData = trend.labels.map((label, i) => {
    const point: Record<string, number> = { time: new Date(label).getTime() };
    for (const s of trend.series) {
      point[s.category] = s.data[i] ?? 0;
    }
    return point;
  });

  return (
    <SectionCard title="Verbrauchstrend" icon={<TrendingUpIcon />}>
      {chartData.length === 0 ? (
        <Typography variant="body2" color="text.secondary">Keine Daten im Zeitraum</Typography>
      ) : (
        <ResponsiveContainer width="100%" height={250}>
          <LineChart data={chartData}>
            <CartesianGrid strokeDasharray="3 3" stroke={ct.lineStroke} />
            <XAxis
              dataKey="time"
              type="number"
              scale="time"
              domain={["dataMin", "dataMax"]}
              tickFormatter={(ts: number) => formatDayMonth(new Date(ts))}
              tick={{ fontSize: 12, fill: ct.tickFill }}
              axisLine={{ stroke: ct.lineStroke }}
              tickLine={{ stroke: ct.lineStroke }}
            />
            <YAxis
              tick={{ fontSize: 12, fill: ct.tickFill }}
              axisLine={{ stroke: ct.lineStroke }}
              tickLine={{ stroke: ct.lineStroke }}
              allowDecimals={false}
            />
            <Tooltip
              {...ct.tooltip}
              labelFormatter={(ts) => {
                const day = new Date(Number(ts));
                return `${formatWeekday(day)}, ${formatDate(day)}`;
              }}
            />
            <Legend />
            {trend.series.map((s, i) => (
              <Line
                key={s.category}
                type="monotone"
                dataKey={s.category}
                stroke={chartColors[i % chartColors.length]}
                strokeWidth={2}
                dot={{ r: 2 }}
              />
            ))}
          </LineChart>
        </ResponsiveContainer>
      )}
    </SectionCard>
  );
}
