/**
 * Charts built on Recharts (React-native SVG) instead of the Plotly CDN.
 *
 * The old ResultsPage injected `<script src="cdn.plot.ly/...">` — that needs
 * internet access, silently shows nothing on an offline lab server, and
 * cannot be styled to match the rest of the app. These components render the
 * same data with no network dependency.
 */
import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Scatter,
  ScatterChart,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

const AXIS = { stroke: "#9ca3af", fontSize: 11 };
const GRID = "#eef0f3";

const tooltipStyle = {
  contentStyle: {
    borderRadius: 8,
    border: "1px solid #e5e7eb",
    boxShadow: "0 8px 24px rgba(16,24,40,.10)",
    fontSize: 12,
  },
} as const;

export function VolcanoChart({
  data,
  height = 320,
}: {
  data: { gene: string; log2fc: number; negLog10P: number; significant?: boolean }[];
  height?: number;
}) {
  const points = data.map((d) => ({ ...d, x: d.log2fc, y: d.negLog10P }));
  return (
    <ResponsiveContainer width="100%" height={height}>
      <ScatterChart margin={{ top: 8, right: 16, bottom: 28, left: 8 }}>
        <CartesianGrid stroke={GRID} />
        <XAxis
          type="number"
          dataKey="x"
          name="log2FC"
          tick={AXIS}
          label={{ value: "log2 fold change", position: "insideBottom", offset: -16, fontSize: 11, fill: "#6b7280" }}
        />
        <YAxis
          type="number"
          dataKey="y"
          name="-log10 p"
          tick={AXIS}
          label={{ value: "-log10 p", angle: -90, position: "insideLeft", fontSize: 11, fill: "#6b7280" }}
        />
        <Tooltip
          {...tooltipStyle}
          formatter={(v) => (typeof v === "number" ? v.toFixed(3) : String(v ?? "—"))}
          labelFormatter={() => ""}
        />
        <Scatter data={points} fill="#337dff" fillOpacity={0.7}>
          {points.map((p, i) => (
            <Cell key={i} fill={p.significant ? "#e11d48" : "#94a3b8"} />
          ))}
        </Scatter>
      </ScatterChart>
    </ResponsiveContainer>
  );
}

export function PCAChart({
  points,
  height = 320,
}: {
  points: { sample: string; pc1: number; pc2: number; group?: string }[];
  height?: number;
}) {
  const groups = Array.from(new Set(points.map((p) => p.group ?? "all")));
  const palette = ["#337dff", "#e11d48", "#10b981", "#f59e0b", "#8b5cf6", "#06b6d4"];
  return (
    <ResponsiveContainer width="100%" height={height}>
      <ScatterChart margin={{ top: 8, right: 16, bottom: 28, left: 8 }}>
        <CartesianGrid stroke={GRID} />
        <XAxis type="number" dataKey="pc1" name="PC1" tick={AXIS} />
        <YAxis type="number" dataKey="pc2" name="PC2" tick={AXIS} />
        <Tooltip
          {...tooltipStyle}
          formatter={(v) => (typeof v === "number" ? v.toFixed(3) : String(v ?? "—"))}
        />
        <Legend wrapperStyle={{ fontSize: 11 }} />
        {groups.map((g, gi) => (
          <Scatter
            key={g}
            name={g}
            data={points.filter((p) => (p.group ?? "all") === g)}
            fill={palette[gi % palette.length]}
          />
        ))}
      </ScatterChart>
    </ResponsiveContainer>
  );
}

export function ExpressionBars({
  data,
  height = 320,
}: {
  data: { gene: string; value: number }[];
  height?: number;
}) {
  return (
    <ResponsiveContainer width="100%" height={height}>
      <BarChart data={data} margin={{ top: 8, right: 16, bottom: 56, left: 8 }}>
        <CartesianGrid stroke={GRID} vertical={false} />
        <XAxis dataKey="gene" tick={{ ...AXIS, fontSize: 10 }} angle={-45} textAnchor="end" interval={0} />
        <YAxis tick={AXIS} />
        <Tooltip {...tooltipStyle} />
        <Bar dataKey="value" fill="#337dff" radius={[3, 3, 0, 0]} />
      </BarChart>
    </ResponsiveContainer>
  );
}

export function TrendLine({
  data,
  xKey,
  yKey,
  height = 300,
  yLabel,
}: {
  data: Record<string, unknown>[];
  xKey: string;
  yKey: string;
  height?: number;
  yLabel?: string;
}) {
  return (
    <ResponsiveContainer width="100%" height={height}>
      <LineChart data={data} margin={{ top: 8, right: 16, bottom: 28, left: 8 }}>
        <CartesianGrid stroke={GRID} />
        <XAxis dataKey={xKey} tick={AXIS} />
        <YAxis tick={AXIS} label={yLabel ? { value: yLabel, angle: -90, position: "insideLeft", fontSize: 11, fill: "#6b7280" } : undefined} />
        <Tooltip {...tooltipStyle} />
        <Line type="monotone" dataKey={yKey} stroke="#337dff" strokeWidth={2} dot={false} />
      </LineChart>
    </ResponsiveContainer>
  );
}

/** Horizontal coverage bars — the CNV view. */
export function CoverageBars({
  data,
  height = 300,
}: {
  data: { chrom: string; value: number }[];
  height?: number;
}) {
  return (
    <ResponsiveContainer width="100%" height={height}>
      <BarChart data={data} layout="vertical" margin={{ top: 8, right: 24, bottom: 8, left: 16 }}>
        <CartesianGrid stroke={GRID} horizontal={false} />
        <XAxis type="number" tick={AXIS} />
        <YAxis type="category" dataKey="chrom" tick={{ ...AXIS, fontSize: 10 }} width={60} />
        <Tooltip {...tooltipStyle} />
        <Bar dataKey="value" radius={[0, 3, 3, 0]}>
          {data.map((d, i) => (
            <Cell key={i} fill={d.value >= 1 ? "#e11d48" : d.value <= -1 ? "#2563eb" : "#94a3b8"} />
          ))}
        </Bar>
      </BarChart>
    </ResponsiveContainer>
  );
}
