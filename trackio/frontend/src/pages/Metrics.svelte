<script>
  import { onMount } from "svelte";
  import { getQueryParam } from "../lib/router.js";
  import LinePlot from "../components/LinePlot.svelte";
  import BarPlot from "../components/BarPlot.svelte";
  import HistogramPlot from "../components/HistogramPlot.svelte";
  import Accordion from "../components/Accordion.svelte";
  import LoadingTrackio from "../components/LoadingTrackio.svelte";
  import RunComparer from "../components/RunComparer.svelte";
  import { getLogsBatch } from "../lib/api.js";
  import {
    createPollingTask,
    getMetricsPollIntervalMs,
    isRateLimitCooldownActive,
    isTabHidden,
  } from "../lib/hostPolling.js";
  import {
    processRunData,
    getMetricColumns,
    groupMetricsByPrefix,
    filterMetricsByRegex,
    computeMetricPlotData,
    computeCombinedPlotData,
    resolveCombinedPlots,
    logsHaveNewData,
  } from "../lib/dataProcessing.js";
  import { buildColorMap } from "../lib/stores.js";
  import { registerSnapshotProvider } from "../lib/viewState.js";
  import {
    AUTO_PANELS_PER_ROW,
    getPlotColumns,
    isAutoPanels,
  } from "../lib/plotLayout.js";

  let {
    project = null,
    selectedRuns = [],
    allRuns = [],
    runConfigs = {},
    smoothing = 10,
    panelsPerRow = AUTO_PANELS_PER_ROW,
    xAxis = "step",
    logScaleX = false,
    logScaleY = false,
    metricFilter = "",
    showHeaders = true,
    showComparer = false,
    appBootstrapReady = false,
    plotOrder = [],
    combinedPlots = [],
    realtimeEnabled = true,
    // eslint-disable-next-line no-useless-assignment -- bindable out-prop to parent
    metricColumns = $bindable([]),
  } = $props();

  let masterData = $state([]);
  let xColumn = $state("step");
  let metrics = $state([]);
  let histogramMetrics = $state([]);
  let histogramItems = $state({});
  let singlePointMetrics = $state(new Set());
  let xLim = $state(null);
  let hasLoaded = $state(false);
  let metricOrder = $state({});
  let dragState = $state({ group: null, index: -1 });
  let pageElement = $state(null);

  let rawDataCache = new Map();
  let refreshTimer = null;
  const refreshTask = createPollingTask();
  const MAX_BATCH_RUNS = 64;

  let colorMap = $derived(buildColorMap(allRuns));

  let metricGroups = $derived.by(() => {
    let filtered = metricFilter
      ? filterMetricsByRegex(metrics, metricFilter)
      : metrics;
    return groupMetricsByPrefix(filtered, plotOrder);
  });

  let groupNames = $derived(Object.keys(metricGroups));

  let combinedCharts = $derived(
    resolveCombinedPlots(combinedPlots, metrics, metricFilter),
  );

  let filteredHistogramMetrics = $derived(
    metricFilter
      ? filterMetricsByRegex(histogramMetrics, metricFilter)
      : histogramMetrics,
  );

  function getPlotResult(metric) {
    return computeMetricPlotData(masterData, xColumn, metric, xLim);
  }

  let autoLayout = $derived(isAutoPanels(panelsPerRow));

  function getGroupCols(items) {
    return getPlotColumns(panelsPerRow, items.length);
  }

  function getOrderedMetrics(key, items) {
    const order = metricOrder[key];
    if (!order) return items;
    const ordered = [];
    for (const m of order) {
      if (items.includes(m)) ordered.push(m);
    }
    for (const m of items) {
      if (!ordered.includes(m)) ordered.push(m);
    }
    return ordered;
  }

  function handleDragStart(groupKey, index, e) {
    dragState = { group: groupKey, index };
    e.dataTransfer.effectAllowed = "move";
    e.dataTransfer.setData("text/plain", "");
  }

  function handleDragOver(groupKey, index, e) {
    if (dragState.group !== groupKey) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
  }

  function handleDrop(groupKey, index, metrics, e) {
    e.preventDefault();
    if (dragState.group !== groupKey || dragState.index === index) {
      dragState = { group: null, index: -1 };
      return;
    }
    const ordered = [...metrics];
    const [moved] = ordered.splice(dragState.index, 1);
    ordered.splice(index, 0, moved);
    metricOrder = { ...metricOrder, [groupKey]: ordered };
    dragState = { group: null, index: -1 };
  }

  function extractHistograms(originals) {
    const latest = new Map();
    for (const r of originals) {
      for (const [key, value] of Object.entries(r)) {
        if (
          !value ||
          typeof value !== "object" ||
          value._type !== "trackio.histogram"
        )
          continue;
        if (!Array.isArray(value.bins) || value.bins.length < 2) continue;
        const mapKey = `${key}\0${r.series_key}`;
        const prev = latest.get(mapKey);
        if (!prev || (r.step ?? 0) >= prev.step) {
          latest.set(mapKey, {
            metric: key,
            key: r.series_key,
            label: r.run,
            step: r.step ?? 0,
            bins: value.bins,
            values: value.values ?? [],
          });
        }
      }
    }
    const byMetric = {};
    for (const item of latest.values()) {
      if (!byMetric[item.metric]) byMetric[item.metric] = [];
      byMetric[item.metric].push(item);
    }
    histogramItems = byMetric;
    histogramMetrics = Object.keys(byMetric).sort();
  }

  function processFromCache() {
    if (!project || selectedRuns.length === 0) {
      masterData = [];
      metrics = [];
      histogramMetrics = [];
      histogramItems = {};
      return;
    }

    const allRows = [];
    for (const run of selectedRuns) {
      const logs = rawDataCache.get(run.id ?? run.name);
      if (!logs) continue;
      const result = processRunData(logs, run, smoothing, xAxis, logScaleX, logScaleY);
      if (result) {
        allRows.push(...result.rows);
        xColumn = result.xColumn;
      }
    }
    masterData = allRows;

    const originals = allRows.filter(
      (r) => r.data_type === "original" || !r.data_type,
    );
    extractHistograms(originals);
    const allCols = getMetricColumns(originals).filter(
      (c) => c !== "run" && c !== "data_type" && c !== "x_axis",
    );
    const cols = allCols.filter((c) => c !== xColumn);
    metrics = cols;
    metricColumns = allCols;

    const countPerRunMetric = new Map();
    for (const r of originals) {
      const run = r.series_key;
      for (const col of cols) {
        if (r[col] == null) continue;
        const key = `${col}\0${run}`;
        countPerRunMetric.set(key, (countPerRunMetric.get(key) || 0) + 1);
      }
    }
    const sp = new Set(cols);
    for (const [key, count] of countPerRunMetric) {
      if (count > 1) {
        sp.delete(key.split("\0")[0]);
      }
    }
    singlePointMetrics = sp;
  }

  async function fetchLogsForRuns(
    runs,
    requestOptions = {},
    projectName = project,
  ) {
    const results = [];
    for (let i = 0; i < runs.length; i += MAX_BATCH_RUNS) {
      const chunk = runs.slice(i, i + MAX_BATCH_RUNS);
      const batch = await getLogsBatch(
        projectName,
        chunk,
        { scalar_only: true },
        requestOptions,
      );
      results.push(...batch);
    }
    return results;
  }

  async function fetchNewRuns(signal) {
    if (!appBootstrapReady) {
      hasLoaded = false;
      return;
    }
    if (!project || selectedRuns.length === 0) {
      masterData = [];
      metrics = [];
      histogramMetrics = [];
      histogramItems = {};
      hasLoaded = true;
      return;
    }

    const requestedProject = project;
    const requestedRuns = selectedRuns;
    const needFetch = requestedRuns.filter((run) => {
      const runKey = run.id ?? run.name;
      return !rawDataCache.has(runKey);
    });
    let fetched = false;
    if (needFetch.length > 0) {
      try {
        const batch = await fetchLogsForRuns(
          needFetch,
          { signal },
          requestedProject,
        );
        if (signal.aborted || requestedProject !== project) return;
        for (const entry of batch) {
          const runKey = entry.run_id ?? entry.run;
          rawDataCache.set(runKey, entry.logs);
          fetched = true;
        }
      } catch (e) {
        if (e?.name === "AbortError") return;
        console.error("Failed to load metric logs:", e);
      }
    }

    if (fetched || !hasLoaded) {
      processFromCache();
    }
    hasLoaded = true;
  }

  async function refreshCachedRuns() {
    if (!realtimeEnabled) return;
    if (!project || selectedRuns.length === 0) return;
    if (isTabHidden()) return;
    if (isRateLimitCooldownActive()) return;
    try {
      await refreshTask.run(async (signal) => {
        const requestedProject = project;
        const requestedRuns = selectedRuns;
        const batch = await fetchLogsForRuns(
          requestedRuns,
          { signal },
          requestedProject,
        );
        if (signal.aborted || requestedProject !== project) return;
        let changed = false;
        for (const entry of batch) {
          const runKey = entry.run_id ?? entry.run;
          const logs = entry.logs;
          const prev = rawDataCache.get(runKey);
          if (!prev || logsHaveNewData(prev, logs)) {
            rawDataCache.set(runKey, logs);
            changed = true;
          }
        }
        if (changed) {
          processFromCache();
        }
        hasLoaded = true;
      });
    } catch (e) {
      if (e?.name !== "AbortError") {
        console.error("Failed to refresh metric logs:", e);
      }
    }
  }

  $effect(() => {
    project;
    selectedRuns;
    appBootstrapReady;
    refreshTask.cancel();
    rawDataCache = project ? rawDataCache : new Map();
    void refreshTask.run(fetchNewRuns, null);
  });

  $effect(() => {
    smoothing;
    xAxis;
    logScaleX;
    logScaleY;
    if (hasLoaded) {
      processFromCache();
    }
  });

  onMount(() => {
    const xMin = getQueryParam("xmin");
    const xMax = getQueryParam("xmax");
    if (xMin != null && xMin !== "" && xMax != null && xMax !== "") {
      const lo = parseFloat(xMin);
      const hi = parseFloat(xMax);
      if (!Number.isNaN(lo) && !Number.isNaN(hi) && lo < hi) {
        xLim = [lo, hi];
      }
    }
    refreshTimer = setInterval(
      refreshCachedRuns,
      getMetricsPollIntervalMs(),
    );
    return () => {
      if (refreshTimer) clearInterval(refreshTimer);
      refreshTask.cancel();
    };
  });

  function visibleMetricNames() {
    const names = [];
    for (const groupName of groupNames) {
      const group = metricGroups[groupName];
      names.push(...getOrderedMetrics(`${groupName}:direct`, group.direct));
      for (const [subName, subMetrics] of Object.entries(group.subgroups)) {
        names.push(...getOrderedMetrics(`${groupName}:${subName}`, subMetrics));
      }
    }
    return names;
  }

  function visibleClipRect(el) {
    let clip = { top: 0, left: 0, bottom: window.innerHeight, right: window.innerWidth };
    for (let node = el; node; node = node.parentElement) {
      const style = getComputedStyle(node);
      if (style.overflowY === "visible" && style.overflowX === "visible") continue;
      const rect = node.getBoundingClientRect();
      clip = {
        top: Math.max(clip.top, rect.top),
        left: Math.max(clip.left, rect.left),
        bottom: Math.min(clip.bottom, rect.bottom),
        right: Math.min(clip.right, rect.right),
      };
    }
    return clip;
  }

  function metricsOnScreen() {
    if (!pageElement) return [];
    const clip = visibleClipRect(pageElement);
    const names = [];
    for (const el of pageElement.querySelectorAll(".plot-container[data-metric]")) {
      if (el.closest(".combined-plot")) continue;
      const rect = el.getBoundingClientRect();
      if (rect.width === 0 || rect.height === 0) continue;
      const visibleHeight = Math.min(rect.bottom, clip.bottom) - Math.max(rect.top, clip.top);
      const visibleWidth = Math.min(rect.right, clip.right) - Math.max(rect.left, clip.left);
      if (visibleHeight >= rect.height / 2 && visibleWidth >= rect.width / 2) {
        names.push(el.dataset.metric);
      }
    }
    return [...new Set(names)];
  }

  function latestX() {
    let latest = null;
    for (const row of masterData) {
      if (row.data_type && row.data_type !== "original") continue;
      const value = row[xColumn];
      if (typeof value === "number" && (latest === null || value > latest)) {
        latest = value;
      }
    }
    return latest;
  }

  onMount(() =>
    registerSnapshotProvider("metrics", () => ({
      x_axis: xColumn,
      x_range: xLim ? [xLim[0], xLim[1]] : null,
      metrics: visibleMetricNames(),
      metrics_on_screen: metricsOnScreen(),
      latest_x: latestX(),
    })),
  );

  function handlePlotSelect(range) {
    if (range && range.length === 2) {
      xLim = range;
    }
  }

  function handleResetZoom() {
    xLim = null;
  }

</script>

<div class="metrics-page" bind:this={pageElement}>
  {#if !appBootstrapReady || !hasLoaded}
    <LoadingTrackio />
  {:else if !project}
    <div class="empty-state">
      <h2>No projects</h2>
      <p>
        Create a project by calling <code>trackio.init(project="…")</code> in your training script.
      </p>
    </div>
  {:else if selectedRuns.length === 0}
    <div class="empty-state">
      <h2>No run selected</h2>
      <p>Select one or more runs in the sidebar.</p>
    </div>
  {:else if masterData.length === 0}
    <div class="empty-state">
      <h2>Start logging with Trackio</h2>
      <p>You can create a new project by calling <code>trackio.init()</code>:</p>
      <pre><code>{'import trackio\ntrackio.init(project="my-project")'}</code></pre>
      <p>Then call <code>trackio.log()</code> to log metrics:</p>
      <pre><code>{'for i in range(10):\n    trackio.log({"loss": 1/(i+1)})'}</code></pre>
      <p>Finally, call <code>trackio.finish()</code> to finish the run:</p>
      <pre><code>{'trackio.finish()'}</code></pre>
    </div>
  {:else}
    {#if showComparer}
      <RunComparer runs={selectedRuns} {runConfigs} {colorMap} />
    {/if}
    {#if combinedCharts.length > 0}
      <Accordion
        label="combined ({combinedCharts.length})"
        open={true}
        hidden={!showHeaders}
      >
        <div
          class="plot-grid"
          class:auto={autoLayout}
          style="--cols: {getGroupCols(combinedCharts)}"
        >
          {#each combinedCharts as chart}
            {@const plotResult = computeCombinedPlotData(masterData, xColumn, chart.metrics, xLim)}
            {#if plotResult.data.length > 0}
              <div class="combined-plot" data-combined-plot={chart.name}>
                <LinePlot
                  data={plotResult.data}
                  x={xColumn}
                  y="value"
                  yLabel={chart.name}
                  title={chart.name}
                  exportName={chart.name}
                  colorField="series_key"
                  colorDisplayField="run"
                  colorLabel="Run"
                  dashField="metric"
                  dashLabel="Metric"
                  dashOrder={chart.metrics}
                  {colorMap}
                  {xLim}
                  yExtent={plotResult.yExtent}
                  onSelect={handlePlotSelect}
                  onResetZoom={handleResetZoom}
                />
                {#if plotResult.singlePointMetrics.length > 0}
                  <div class="combined-plot-note">
                    Logged only once, so no line is drawn: {plotResult.singlePointMetrics.join(", ")}
                  </div>
                {/if}
              </div>
            {/if}
          {/each}
        </div>
      </Accordion>
    {/if}

    {#each groupNames as groupName}
      {@const group = metricGroups[groupName]}
      {@const directKey = `${groupName}:direct`}
      {@const orderedDirect = getOrderedMetrics(directKey, group.direct)}
      {@const directCols = getGroupCols(orderedDirect)}
      {@const directCount = group.direct.length}
      {@const subCount = Object.values(group.subgroups).reduce((a, b) => a + b.length, 0)}
      {@const totalCount = directCount + subCount}

      <Accordion
        label="{groupName} ({totalCount})"
        open={true}
        hidden={!showHeaders}
      >
        {#if orderedDirect.length > 0}
          <div class="plot-grid" class:auto={autoLayout} style="--cols: {directCols}">
            {#each orderedDirect as metric, i}
              {@const plotResult = getPlotResult(metric)}
              {@const plotData = plotResult.data}
              {@const yExtent = plotResult.yExtent}
              {@const useBar = singlePointMetrics.has(metric)}
              {@const directTitle = showHeaders ? metric.split("/").slice(1).join("/") || metric : metric}
              {#if plotData.length > 0}
                {#if useBar}
                  <BarPlot
                    data={plotData}
                    y={metric}
                    title={directTitle}
                    colorField="series_key"
                    colorDisplayField="run"
                    {colorMap}
                    draggable={true}
                    ondragstart={(e) => handleDragStart(directKey, i, e)}
                    ondragover={(e) => handleDragOver(directKey, i, e)}
                    ondrop={(e) => handleDrop(directKey, i, orderedDirect, e)}
                  />
                {:else}
                  <LinePlot
                    data={plotData}
                    x={xColumn}
                    y={metric}
                    title={directTitle}
                    colorField="series_key"
                    colorDisplayField="run"
                    {colorMap}
                    {xLim}
                    {yExtent}
                    onSelect={handlePlotSelect}
                    onResetZoom={handleResetZoom}
                    draggable={true}
                    ondragstart={(e) => handleDragStart(directKey, i, e)}
                    ondragover={(e) => handleDragOver(directKey, i, e)}
                    ondrop={(e) => handleDrop(directKey, i, orderedDirect, e)}
                  />
                {/if}
              {/if}
            {/each}
          </div>
        {/if}

        <div class="subgroup-list">
          {#each Object.entries(group.subgroups) as [subName, subMetrics]}
            {@const subKey = `${groupName}:${subName}`}
            {@const orderedSub = getOrderedMetrics(subKey, subMetrics)}
            {@const subCols = getGroupCols(orderedSub)}
            <Accordion
              label="{subName} ({subMetrics.length})"
              open={true}
              hidden={!showHeaders}
            >
              <div class="plot-grid" class:auto={autoLayout} style="--cols: {subCols}">
                {#each orderedSub as metric, i}
                  {@const plotResult = getPlotResult(metric)}
                  {@const plotData = plotResult.data}
                  {@const yExtent = plotResult.yExtent}
                  {@const useBar = singlePointMetrics.has(metric)}
                  {@const subTitle = showHeaders ? metric.split("/").slice(2).join("/") || metric : metric}
                  {#if plotData.length > 0}
                    {#if useBar}
                      <BarPlot
                        data={plotData}
                        y={metric}
                        title={subTitle}
                        colorField="series_key"
                        colorDisplayField="run"
                        {colorMap}
                        draggable={true}
                        ondragstart={(e) => handleDragStart(subKey, i, e)}
                        ondragover={(e) => handleDragOver(subKey, i, e)}
                        ondrop={(e) => handleDrop(subKey, i, orderedSub, e)}
                      />
                    {:else}
                      <LinePlot
                        data={plotData}
                        x={xColumn}
                        y={metric}
                        title={subTitle}
                        colorField="series_key"
                        colorDisplayField="run"
                        {colorMap}
                        {xLim}
                        {yExtent}
                        onSelect={handlePlotSelect}
                        onResetZoom={handleResetZoom}
                        draggable={true}
                        ondragstart={(e) => handleDragStart(subKey, i, e)}
                        ondragover={(e) => handleDragOver(subKey, i, e)}
                        ondrop={(e) => handleDrop(subKey, i, orderedSub, e)}
                      />
                    {/if}
                  {/if}
                {/each}
              </div>
            </Accordion>
          {/each}
        </div>
      </Accordion>
    {/each}

    {#if filteredHistogramMetrics.length > 0}
      <Accordion
        label="histograms ({filteredHistogramMetrics.length})"
        open={true}
        hidden={!showHeaders}
      >
        <div
          class="plot-grid"
          class:auto={autoLayout}
          style="--cols: {getGroupCols(filteredHistogramMetrics)}"
        >
          {#each filteredHistogramMetrics as metric}
            <HistogramPlot
              items={histogramItems[metric]}
              title={metric}
              {metric}
              {colorMap}
            />
          {/each}
        </div>
      </Accordion>
    {/if}
  {/if}
</div>

<style>
  .metrics-page {
    padding: 20px 24px;
    overflow-y: auto;
    flex: 1;
    min-height: 0;
  }
  .plot-grid {
    --plot-gap: 16px;
    --plot-min-width: 300px;
    --plot-max-cols: 4;
    display: grid;
    grid-template-columns: repeat(var(--cols, 1), minmax(0, 1fr));
    gap: var(--plot-gap);
  }
  .plot-grid.auto {
    grid-template-columns: repeat(
      auto-fill,
      minmax(
        min(
          100%,
          max(
            var(--plot-min-width),
            (100% - (var(--plot-max-cols) - 1) * var(--plot-gap)) /
              var(--plot-max-cols) - 0.01px
          )
        ),
        1fr
      )
    );
  }
  .plot-grid :global(.plot-container) {
    min-width: 0;
    width: 100%;
  }
  .combined-plot {
    min-width: 0;
    display: flex;
    flex-direction: column;
  }
  .combined-plot-note {
    margin-top: 4px;
    font-size: 12px;
    color: var(--body-text-color-subdued, #6b7280);
  }
  .subgroup-list {
    margin-top: 16px;
  }
  .empty-state {
    max-width: 640px;
    padding: 40px 24px;
    color: var(--body-text-color, #1f2937);
  }
  .empty-state h2 {
    margin: 0 0 8px;
    font-size: 20px;
    font-weight: 700;
  }
  .empty-state p {
    margin: 12px 0 8px;
    color: var(--body-text-color-subdued, #6b7280);
  }
  .empty-state pre {
    background: var(--background-fill-secondary, #f9fafb);
    padding: 16px;
    border-radius: var(--radius-lg, 8px);
    border: 1px solid var(--border-color-primary, #e5e7eb);
    font-size: 13px;
    overflow-x: auto;
  }
  .empty-state code {
    background: var(--background-fill-secondary, #f0f0f0);
    padding: 1px 5px;
    border-radius: var(--radius-sm, 4px);
    font-size: 13px;
  }
  .empty-state pre code {
    background: none;
    padding: 0;
  }
</style>
