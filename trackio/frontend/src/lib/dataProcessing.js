const RESERVED_KEYS = [
  "project",
  "run",
  "timestamp",
  "step",
  "time",
  "metrics",
];

export const SOURCE_VALUES = Symbol("sourceValues");

function keepSourceValue(row, col) {
  (row[SOURCE_VALUES] ??= {})[col] = row[col];
}

export function sourceValue(row, col) {
  const source = row[SOURCE_VALUES];
  return source && Object.hasOwn(source, col) ? source[col] : row[col];
}

export function originalRowsToCSV(data) {
  if (!data || data.length === 0) return null;
  const originals = data.filter(
    (d) => d.data_type === "original" || !d.data_type,
  );
  if (originals.length === 0) return null;

  const cols = Object.keys(originals[0]).filter((k) => k !== "data_type");
  const header = cols
    .map((c) => (/[,"]/.test(c) ? `"${c.replace(/"/g, '""')}"` : c))
    .join(",");
  const rows = originals.map((row) =>
    cols
      .map((c) => {
        const v = sourceValue(row, c);
        if (v == null) return "";
        if (typeof v === "string" && (v.includes(",") || v.includes('"')))
          return `"${v.replace(/"/g, '""')}"`;
        return v;
      })
      .join(","),
  );
  return [header, ...rows].join("\n");
}

export function processRunData(
  logs,
  run,
  smoothingGranularity,
  xAxis,
  logScaleX,
  logScaleY,
) {
  if (!logs || logs.length === 0) return null;

  let rows = logs.map((row) => ({ ...row }));

  if (!Object.hasOwn(rows[0], "step")) {
    rows.forEach((r, i) => (r.step = i));
  }

  let xColumn = "step";
  if (xAxis === "time" && Object.hasOwn(rows[0], "timestamp")) {
    const firstTs = new Date(rows[0].timestamp).getTime();
    rows.forEach((r) => {
      r.time = (new Date(r.timestamp).getTime() - firstTs) / 1000;
    });
    xColumn = "time";
  } else if (
    xAxis !== "step" &&
    rows.some((r) => typeof r[xAxis] === "number" && isFinite(r[xAxis]))
  ) {
    xColumn = xAxis;
  }

  if (logScaleX) {
    rows.forEach((r) => {
      if (r[xColumn] != null) {
        const v = r[xColumn];
        keepSourceValue(r, xColumn);
        if (xColumn === "time") {
          r[xColumn] = Math.log10(Math.max(v, 0) + 1);
        } else {
          r[xColumn] = v <= 0 ? Math.log10(Math.max(v, 0) + 1) : Math.log10(v);
        }
      }
    });
  }

  const numericCols = getNumericColumns(rows);
  const yCols = numericCols.filter(
    (c) => !RESERVED_KEYS.includes(c) && c !== xColumn,
  );

  if (logScaleY) {
    rows.forEach((r) => {
      yCols.forEach((col) => {
        if (r[col] != null && typeof r[col] === "number") {
          const v = r[col];
          keepSourceValue(r, col);
          r[col] = v <= 0 ? Math.log10(Math.max(v, 0) + 1) : Math.log10(v);
        }
      });
    });
  }

  const runId = typeof run === "string" ? run : (run?.id ?? run?.name);
  const runName = typeof run === "string" ? run : (run?.name ?? run?.id);

  if (smoothingGranularity > 0) {
    const originals = rows.map((r) => ({
      ...r,
      run: runName,
      run_id: runId,
      series_key: runId,
      data_type: "original",
    }));
    const smoothed = smoothData(rows, yCols, smoothingGranularity).map(
      (r) => ({
        ...r,
        run: runName,
        run_id: runId,
        series_key: runId,
        data_type: "smoothed",
      }),
    );
    return { rows: [...originals, ...smoothed], xColumn };
  }

  return {
    rows: rows.map((r) => ({
      ...r,
      run: runName,
      run_id: runId,
      series_key: runId,
      data_type: "original",
    })),
    xColumn,
  };
}

function smoothData(rows, cols, windowSize) {
  const w = Math.max(3, Math.min(windowSize, rows.length));
  const half = Math.floor(w / 2);
  const prefixSums = {};
  const prefixCounts = {};
  cols.forEach((col) => {
    const sums = new Float64Array(rows.length + 1);
    const counts = new Uint32Array(rows.length + 1);
    for (let i = 0; i < rows.length; i++) {
      const value = rows[i][col];
      const isNumeric = value != null && typeof value === "number";
      sums[i + 1] = sums[i] + (isNumeric ? value : 0);
      counts[i + 1] = counts[i] + (isNumeric ? 1 : 0);
    }
    prefixSums[col] = sums;
    prefixCounts[col] = counts;
  });
  return rows.map((row, i) => {
    const smoothed = { ...row };
    const start = Math.max(0, i - half);
    const end = Math.min(rows.length, i + half + 1);
    cols.forEach((col) => {
      if (row[col] == null || typeof row[col] !== "number") return;
      const count = prefixCounts[col][end] - prefixCounts[col][start];
      smoothed[col] =
        count > 0
          ? (prefixSums[col][end] - prefixSums[col][start]) / count
          : row[col];
    });
    return smoothed;
  });
}

export function getNumericColumns(rows) {
  if (!rows || rows.length === 0) return [];
  const cols = new Set();
  rows.forEach((row) => {
    Object.keys(row).forEach((key) => {
      if (typeof row[key] === "number" && isFinite(row[key])) {
        cols.add(key);
      }
    });
  });
  return Array.from(cols);
}

export function getMetricColumns(rows) {
  return getNumericColumns(rows).filter((c) => !RESERVED_KEYS.includes(c));
}

export function computeMetricPlotData(masterData, xColumn, metric, xLim) {
  let relevant = masterData.filter(
    (r) => r[metric] != null && r[metric] !== undefined,
  );
  if (xLim) {
    const groups = new Map();
    for (const r of relevant) {
        const key = `${r.series_key || r.run || ""}\0${r.data_type || "original"}`;
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(r);
    }
    const filtered = [];
    for (const [, rows] of groups) {
      rows.sort((a, b) => a[xColumn] - b[xColumn]);
      let lo = 0;
      let hi = rows.length - 1;
      while (lo < rows.length && rows[lo][xColumn] < xLim[0]) lo++;
      while (hi >= 0 && rows[hi][xColumn] > xLim[1]) hi--;
      lo = Math.max(0, lo - 1);
      hi = Math.min(rows.length - 1, hi + 1);
      filtered.push(...rows.slice(lo, hi + 1));
    }
    relevant = filtered;
  }
  const originals = relevant.filter(
    (r) => r.data_type === "original" || !r.data_type,
  );
  let yExtent = undefined;
  if (originals.length > 0) {
    let yMin = Infinity;
    let yMax = -Infinity;
    for (const r of originals) {
      const v = r[metric];
      if (v != null) {
        if (v < yMin) yMin = v;
        if (v > yMax) yMax = v;
      }
    }
    if (yMin !== Infinity) yExtent = [yMin, yMax];
  }
  return {
    data: downsample(relevant, xColumn, metric, "series_key", xLim, [
      "run",
      "series_key",
    ]).data,
    yExtent,
  };
}

function downsampleImpl(data, x, y, colorField, xLim, extraFields = []) {
  const columns = [x, y];
  if (colorField && Object.hasOwn(data[0], colorField)) {
    columns.push(colorField);
  }
  columns.push(...extraFields);

  let filtered = data.map((r) => {
    const out = {};
    [...new Set(columns)].forEach((c) => (out[c] = r[c]));
    if (r.data_type) out.data_type = r.data_type;
    if (r.run) out.run = r.run;
    if (r[SOURCE_VALUES]) out[SOURCE_VALUES] = r[SOURCE_VALUES];
    return out;
  });

  const dataXMin = Math.min(...filtered.map((r) => r[x]).filter((v) => v != null));
  const dataXMax = Math.max(...filtered.map((r) => r[x]).filter((v) => v != null));

  let updatedXLim = xLim;
  if (xLim) {
    const [xMin, xMax] = [xLim[0] ?? dataXMin, xLim[1] ?? dataXMax];
    updatedXLim = [xMin, xMax];
  }

  const groups = {};
  if (colorField) {
    filtered.forEach((r) => {
      const key = r[colorField] || "__default";
      if (!groups[key]) groups[key] = [];
      groups[key].push(r);
    });
  } else {
    groups["__default"] = filtered;
  }

  const result = [];
  const nBins = 100;

  Object.values(groups).forEach((groupData) => {
    groupData.sort((a, b) => (a[x] || 0) - (b[x] || 0));

    if (groupData.length < 500) {
      result.push(...groupData);
      return;
    }

    const gXMin = updatedXLim ? updatedXLim[0] : dataXMin;
    const gXMax = updatedXLim ? updatedXLim[1] : dataXMax;

    if (gXMin === gXMax) {
      result.push(...groupData);
      return;
    }

    const targetBinSize = (gXMax - gXMin) / nBins;
    const binSize = 2 ** Math.ceil(Math.log2(targetBinSize));
    if (!Number.isFinite(binSize) || binSize <= 0) {
      result.push(...groupData);
      return;
    }
    const bins = new Map();

    groupData.forEach((r) => {
      const val = r[x];
      if (val == null) return;
      const binIdx = Math.min(
        Math.floor((val - gXMin) / binSize),
        nBins - 1,
      );
      if (!bins.has(binIdx)) bins.set(binIdx, []);
      bins.get(binIdx).push(r);
    });

    bins.forEach((binData) => {
      if (binData.length === 0) return;
      let minRow = binData[0];
      let maxRow = binData[0];
      binData.forEach((r) => {
        if (r[y] < minRow[y]) minRow = r;
        if (r[y] > maxRow[y]) maxRow = r;
      });
      result.push(minRow);
      if (minRow !== maxRow) result.push(maxRow);
    });
  });

  result.sort((a, b) => (a[x] || 0) - (b[x] || 0));
  return { data: result, xLim: updatedXLim };
}

export function downsample(data, x, y, colorField, xLim, extraFields = []) {
  if (!data || data.length === 0) return { data, xLim };

  const splitByDataType =
    data.some((r) => r.data_type) &&
    colorField &&
    data[0] &&
    Object.hasOwn(data[0], colorField);

  if (splitByDataType) {
    const chunks = new Map();
    for (const r of data) {
      const key = `${r[colorField] ?? "__default"}\0${r.data_type ?? "original"}`;
      if (!chunks.has(key)) chunks.set(key, []);
      chunks.get(key).push(r);
    }
    const merged = [];
    let mergedXLim = xLim;
    for (const chunk of chunks.values()) {
      const out = downsampleImpl(chunk, x, y, colorField, xLim, extraFields);
      merged.push(...out.data);
      mergedXLim = out.xLim;
    }
    merged.sort((a, b) => (a[x] || 0) - (b[x] || 0));
    return { data: merged, xLim: mergedXLim };
  }

  return downsampleImpl(data, x, y, colorField, xLim, extraFields);
}

export function matchesPattern(metric, pattern) {
  if (pattern === metric) return true;
  if (pattern.endsWith("/*") && metric.startsWith(pattern.slice(0, -1))) return true;
  if (pattern.includes("*")) {
    const re = new RegExp("^" + pattern.replace(/\*/g, ".*") + "$");
    return re.test(metric);
  }
  return false;
}

export function parseCombinedPlots(spec) {
  if (typeof spec !== "string") return [];
  const plots = [];
  for (const entry of spec.split(";")) {
    const eq = entry.indexOf("=");
    const name = eq === -1 ? "" : entry.slice(0, eq).trim();
    const patterns = (eq === -1 ? entry : entry.slice(eq + 1))
      .split(",")
      .map((p) => p.trim())
      .filter(Boolean);
    if (patterns.length === 0) continue;
    plots.push({ name: name || patterns.join(", "), patterns });
  }
  return plots;
}

export function resolveCombinedPlots(combinedPlots, metrics, metricFilter = "") {
  const resolved = [];
  for (const plot of combinedPlots ?? []) {
    const members = [];
    for (const pattern of plot.patterns) {
      const matched = metrics.filter((m) => matchesPattern(m, pattern)).sort();
      for (const m of matched) {
        if (!members.includes(m)) members.push(m);
      }
    }
    if (members.length === 0) continue;
    if (
      metricFilter &&
      filterMetricsByRegex([plot.name, ...members], metricFilter).length === 0
    ) {
      continue;
    }
    resolved.push({ name: plot.name, metrics: members });
  }
  return resolved;
}

export function computeCombinedPlotData(masterData, xColumn, metrics, xLim) {
  const empty = { data: [], yExtent: undefined, singlePointMetrics: [] };
  if (!metrics || metrics.length === 0) return empty;

  const series = new Map();
  for (const metric of metrics) {
    for (const row of masterData) {
      const value = row[metric];
      if (value == null) continue;
      const seriesId = `${row.series_key || row.run || ""}\0${metric}`;
      const key = `${seriesId}\0${row.data_type || "original"}`;
      if (!series.has(key)) series.set(key, []);
      series.get(key).push({
        [xColumn]: row[xColumn],
        value,
        run: row.run,
        series_key: row.series_key,
        metric,
        series_id: seriesId,
        data_type: row.data_type,
        ...(row[SOURCE_VALUES] && {
          [SOURCE_VALUES]: {
            [xColumn]: sourceValue(row, xColumn),
            value: sourceValue(row, metric),
          },
        }),
      });
    }
  }

  const maxPointsPerMetric = new Map();
  let relevant = [];
  for (const rows of series.values()) {
    if (!rows[0].data_type || rows[0].data_type === "original") {
      const metric = rows[0].metric;
      maxPointsPerMetric.set(
        metric,
        Math.max(maxPointsPerMetric.get(metric) ?? 0, rows.length),
      );
    }
    if (!xLim) {
      relevant.push(...rows);
      continue;
    }
    rows.sort((a, b) => a[xColumn] - b[xColumn]);
    let lo = 0;
    let hi = rows.length - 1;
    while (lo < rows.length && rows[lo][xColumn] < xLim[0]) lo++;
    while (hi >= 0 && rows[hi][xColumn] > xLim[1]) hi--;
    lo = Math.max(0, lo - 1);
    hi = Math.min(rows.length - 1, hi + 1);
    relevant.push(...rows.slice(lo, hi + 1));
  }
  if (relevant.length === 0) return empty;

  let yMin = Infinity;
  let yMax = -Infinity;
  for (const row of relevant) {
    if (row.data_type && row.data_type !== "original") continue;
    if (row.value < yMin) yMin = row.value;
    if (row.value > yMax) yMax = row.value;
  }

  const data = downsample(relevant, xColumn, "value", "series_id", xLim, [
    "run",
    "series_key",
    "metric",
  ]).data.map((row) => {
    const out = { ...row };
    delete out.series_id;
    return out;
  });

  return {
    data,
    yExtent: yMin !== Infinity ? [yMin, yMax] : undefined,
    singlePointMetrics: metrics.filter((m) => maxPointsPerMetric.get(m) === 1),
  };
}

export function groupMetricsByPrefix(metrics, plotOrder = []) {
  const noPrefix = [];
  const withPrefix = {};

  metrics.forEach((m) => {
    if (m.includes("/")) {
      const parts = m.split("/");
      const prefix = parts[0];
      if (!withPrefix[prefix]) withPrefix[prefix] = { direct: [], subgroups: {} };
      if (parts.length === 2) {
        withPrefix[prefix].direct.push(m);
      } else {
        const sub = parts[1];
        if (!withPrefix[prefix].subgroups[sub])
          withPrefix[prefix].subgroups[sub] = [];
        withPrefix[prefix].subgroups[sub].push(m);
      }
    } else {
      noPrefix.push(m);
    }
  });

  function sortMetrics(items) {
    if (!plotOrder || plotOrder.length === 0) return items.sort();
    const ordered = [];
    const remaining = [...items];
    for (const pattern of plotOrder) {
      for (let i = remaining.length - 1; i >= 0; i--) {
        if (matchesPattern(remaining[i], pattern)) {
          ordered.push(remaining[i]);
          remaining.splice(i, 1);
        }
      }
    }
    remaining.sort();
    return [...ordered, ...remaining];
  }

  function getGroupPriority(groupName) {
    if (!plotOrder || plotOrder.length === 0) return Infinity;
    for (let i = 0; i < plotOrder.length; i++) {
      const patternGroup = plotOrder[i].includes("/") ? plotOrder[i].split("/")[0] : "charts";
      if (patternGroup === groupName) return i;
    }
    return Infinity;
  }

  const groups = {};
  if (noPrefix.length > 0) {
    groups["charts"] = { direct: sortMetrics(noPrefix), subgroups: {} };
  }

  const prefixKeys = Object.keys(withPrefix);
  prefixKeys.sort((a, b) => {
    const pa = getGroupPriority(a);
    const pb = getGroupPriority(b);
    if (pa !== pb) return pa - pb;
    return a.localeCompare(b);
  });

  prefixKeys.forEach((prefix) => {
    const g = withPrefix[prefix];
    g.direct = sortMetrics(g.direct);
    Object.keys(g.subgroups).forEach((s) => {
      g.subgroups[s] = sortMetrics(g.subgroups[s]);
    });
    groups[prefix] = g;
  });

  if ("charts" in groups) {
    const chartsPriority = getGroupPriority("charts");
    if (chartsPriority < Infinity) {
      const entries = Object.entries(groups);
      entries.sort(([a], [b]) => {
        const pa = a === "charts" ? chartsPriority : getGroupPriority(a);
        const pb = b === "charts" ? chartsPriority : getGroupPriority(b);
        if (pa !== pb) return pa - pb;
        return a.localeCompare(b);
      });
      const sorted = {};
      entries.forEach(([k, v]) => { sorted[k] = v; });
      return sorted;
    }
  }

  return groups;
}

export function buildColorSpecKey(data, colorField, colorMap) {
  if (!colorField || !data || data.length === 0) return "";
  const seen = new Set();
  const parts = [];
  for (const d of data) {
    const name = d[colorField];
    if (name && !seen.has(name)) {
      seen.add(name);
      parts.push(`${name}:${colorMap[name] ?? "#999"}`);
    }
  }
  parts.sort();
  return parts.join("|");
}

function logMarker(log) {
  if (!log) return null;
  const step = typeof log.step === "number" ? log.step : null;
  const ts = log.timestamp ?? null;
  return { step, ts };
}

// Returns true when the freshly fetched `next` log array carries data the
// cached `prev` array doesn't. We can't use `next.length !== prev.length`
// because the backend caps each response at ~1500 points — once a run
// crosses that threshold, length stops changing and realtime charts freeze.
// Instead compare the last (step, timestamp) pair, which advances with every
// new log even when the returned slice is truncated.
export function logsHaveNewData(prev, next) {
  if (!prev || !next) return Boolean(next);
  if (next.length !== prev.length) return true;
  if (next.length === 0) return false;
  const a = logMarker(prev[prev.length - 1]);
  const b = logMarker(next[next.length - 1]);
  if (!a || !b) return true;
  return a.step !== b.step || a.ts !== b.ts;
}

export function filterMetricsByRegex(metrics, pattern) {
  if (!pattern || !pattern.trim()) return metrics;
  try {
    const re = new RegExp(pattern, "i");
    return metrics.filter((m) => re.test(m));
  } catch {
    return metrics.filter((m) => m.toLowerCase().includes(pattern.toLowerCase()));
  }
}
