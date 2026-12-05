import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import axios from 'axios'
import { TrendingUp, RefreshCw } from 'lucide-react'

interface SeriesPoint {
  timestamp: number
  time: string
  value: number
}

export default function MetricsChart() {
  const [metric, setMetric] = useState<'cpu' | 'memory' | 'restarts'>('cpu')
  const [range, setRange] = useState<'1h' | '6h' | '24h'>('1h')

  const { data, isFetching } = useQuery<{ series: SeriesPoint[]; query: string }>({
    queryKey: ['metrics-history', metric, range],
    queryFn: () =>
      axios.get(`/api/metrics/history?metric=${metric}&range=${range}`).then((r) => r.data),
    refetchInterval: 30000,
    retry: 1,
  })

  const series = data?.series ?? []
  const maxVal = series.length > 0 ? Math.max(...series.map((p) => p.value), 1) : 100
  const minVal = series.length > 0 ? Math.min(...series.map((p) => p.value), 0) : 0
  const span = Math.max(maxVal - minVal, 1)

  const width = 600
  const height = 140
  const padX = 8
  const padY = 12

  const points = series.map((p, idx) => {
    const x =
      series.length === 1
        ? width / 2
        : padX + (idx / (series.length - 1)) * (width - padX * 2)
    const y = height - padY - ((p.value - minVal) / span) * (height - padY * 2)
    return { x, y, ...p }
  })

  const polyline = points.map((p) => `${p.x},${p.y}`).join(' ')
  const areaPath =
    points.length > 1
      ? `M ${points[0].x},${height - padY} L ${points.map((p) => `${p.x},${p.y}`).join(' L ')} L ${
          points[points.length - 1].x
        },${height - padY} Z`
      : ''

  const colorMap = {
    cpu: { stroke: '#3b82f6', fill: 'rgba(59, 130, 246, 0.18)', label: 'CPU Usage (%)' },
    memory: { stroke: '#a855f7', fill: 'rgba(168, 85, 247, 0.18)', label: 'Memory Usage (%)' },
    restarts: { stroke: '#f59e0b', fill: 'rgba(245, 158, 11, 0.18)', label: 'Pod Restarts' },
  }
  const activeColor = colorMap[metric]

  return (
    <div className="bg-gray-900 rounded-xl border border-gray-800 p-5 shadow-sm">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 mb-4">
        <div className="flex items-center gap-2">
          <TrendingUp size={16} className="text-blue-400" />
          <h3 className="text-sm font-semibold text-gray-100">
            Historical Telemetry (Prometheus)
          </h3>
          {isFetching && <RefreshCw size={12} className="animate-spin text-gray-500" />}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {/* Metric selector */}
          <div className="flex bg-gray-950 p-0.5 rounded-lg border border-gray-800">
            {(['cpu', 'memory', 'restarts'] as const).map((m) => (
              <button
                key={m}
                onClick={() => setMetric(m)}
                className={`px-2.5 py-1 rounded-md text-xs font-medium uppercase transition ${
                  metric === m
                    ? 'bg-blue-600 text-white'
                    : 'text-gray-400 hover:text-white'
                }`}
              >
                {m}
              </button>
            ))}
          </div>

          {/* Time range selector */}
          <div className="flex bg-gray-950 p-0.5 rounded-lg border border-gray-800">
            {(['1h', '6h', '24h'] as const).map((r) => (
              <button
                key={r}
                onClick={() => setRange(r)}
                className={`px-2 py-1 rounded-md text-xs font-mono transition ${
                  range === r
                    ? 'bg-gray-800 text-blue-400'
                    : 'text-gray-400 hover:text-white'
                }`}
              >
                {r}
              </button>
            ))}
          </div>
        </div>
      </div>

      {series.length === 0 ? (
        <div className="h-36 flex flex-col items-center justify-center text-xs text-gray-500 bg-gray-950/50 rounded-lg border border-gray-800/80">
          <p>No time-series data returned from Prometheus for {activeColor.label}.</p>
          <p className="text-[11px] text-gray-600 font-mono mt-1">
            Ensure node-exporter / kube-state-metrics targets are scraped by Prometheus.
          </p>
        </div>
      ) : (
        <div className="space-y-2">
          <svg
            viewBox={`0 0 ${width} ${height}`}
            className="w-full h-36 overflow-visible"
            preserveAspectRatio="none"
          >
            {areaPath && <path d={areaPath} fill={activeColor.fill} />}
            <polyline
              fill="none"
              stroke={activeColor.stroke}
              strokeWidth="2"
              strokeLinejoin="round"
              strokeLinecap="round"
              points={polyline}
            />
          </svg>
          <div className="flex justify-between text-[10px] text-gray-500 font-mono px-1">
            <span>{series[0]?.time}</span>
            <span>
              Min: {minVal} • Max: {maxVal} • Latest: {series[series.length - 1]?.value}
            </span>
            <span>{series[series.length - 1]?.time}</span>
          </div>
        </div>
      )}
    </div>
  )
}
