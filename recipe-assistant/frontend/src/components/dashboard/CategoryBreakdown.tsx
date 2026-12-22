import { Typography } from "@mui/material";
import CategoryIcon from "@mui/icons-material/Category";
import { BarChart, Bar, XAxis, YAxis, Tooltip, Legend, ResponsiveContainer } from "recharts";
import { chartColors } from "../../theme";
import type { CategoryCount } from "../../types";
import SectionCard from "../common/SectionCard";
import { useChartTheme } from "./useChartTheme";

interface Props {
  categories: CategoryCount[];
}

export default function CategoryBreakdown({ categories }: Props) {
  const ct = useChartTheme();
  return (
    <SectionCard title="Kategorien" icon={<CategoryIcon />}>
      {categories.length === 0 ? (
        <Typography variant="body2" color="text.secondary">Keine Daten</Typography>
      ) : (
        <ResponsiveContainer width="100%" height={200}>
          <BarChart data={categories} layout="vertical">
            <XAxis type="number" tick={{ fontSize: 11, fill: ct.tickFill }} axisLine={{ stroke: ct.lineStroke }} tickLine={{ stroke: ct.lineStroke }} />
            <YAxis type="category" dataKey="category" tick={{ fontSize: 11, fill: ct.tickFill }} axisLine={{ stroke: ct.lineStroke }} tickLine={{ stroke: ct.lineStroke }} width={100} />
            <Tooltip {...ct.tooltip} cursor={{ fill: ct.lineStroke }} />
            <Legend />
            <Bar dataKey="inventory_count" name="Bestand" fill={chartColors[0]} stackId="a" />
            <Bar dataKey="on_order_count" name="Bestellt" fill={chartColors[1]} stackId="a" />
          </BarChart>
        </ResponsiveContainer>
      )}
    </SectionCard>
  );
}
