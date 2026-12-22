import { Typography } from "@mui/material";
import WarehouseIcon from "@mui/icons-material/Warehouse";
import { BarChart, Bar, XAxis, YAxis, Tooltip, ResponsiveContainer } from "recharts";
import { chartColors } from "../../theme";
import type { StorageLocationCount } from "../../types";
import SectionCard from "../common/SectionCard";
import { useChartTheme } from "./useChartTheme";

interface Props {
  locations: StorageLocationCount[];
}

export default function StorageLocations({ locations }: Props) {
  const ct = useChartTheme();
  return (
    <SectionCard title="Lagerorte" icon={<WarehouseIcon />}>
      {locations.length === 0 ? (
        <Typography variant="body2" color="text.secondary">Keine Lagerorte</Typography>
      ) : (
        <ResponsiveContainer width="100%" height={200}>
          <BarChart data={locations} layout="vertical">
            <XAxis type="number" tick={{ fontSize: 11, fill: ct.tickFill }} axisLine={{ stroke: ct.lineStroke }} tickLine={{ stroke: ct.lineStroke }} />
            <YAxis type="category" dataKey="name" tick={{ fontSize: 11, fill: ct.tickFill }} axisLine={{ stroke: ct.lineStroke }} tickLine={{ stroke: ct.lineStroke }} width={100} />
            <Tooltip {...ct.tooltip} cursor={{ fill: ct.lineStroke }} />
            <Bar dataKey="item_count" name="Artikel" fill={chartColors[1]} radius={[0, 3, 3, 0]} />
          </BarChart>
        </ResponsiveContainer>
      )}
    </SectionCard>
  );
}
