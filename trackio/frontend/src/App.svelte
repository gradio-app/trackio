<script>
  import { compileConfigFilter, filterRunsByConfig, filterRunsByName, parseConfigFilters } from "./lib/runFilters.js";
  import { onMount } from "svelte";
  import Navbar from "./components/Navbar.svelte";
  import Sidebar from "./components/Sidebar.svelte";
  import AlertPanel from "./components/AlertPanel.svelte";
  import Metrics from "./pages/Metrics.svelte";
  import Traces from "./pages/Traces.svelte";
  import SystemMetrics from "./pages/SystemMetrics.svelte";
  import Media from "./pages/Media.svelte";
  import Reports from "./pages/Reports.svelte";
  import Runs from "./pages/Runs.svelte";
  import RunDetail from "./pages/RunDetail.svelte";
  import Files from "./pages/Files.svelte";
  import ArtifactsSidebar from "./components/ArtifactsSidebar.svelte";
  import { DEFAULT_LOGO_URLS } from "./components/Logo.svelte";
  import ArtifactsDetail from "./pages/ArtifactsDetail.svelte";
  import {
    getAllProjects,
    getRunsForProject,
    getRunConfigs,
    getAlerts,
    getTabAvailability,
    getRunMutationStatus,
    getSettings,
    getReadOnlySource,
    isStaticMode,
    setMediaDir,
  } from "./lib/api.js";
  import {
    getAppPollIntervalMs,
    isRateLimitCooldownActive,
    isTabHidden,
  } from "./lib/hostPolling.js";
  import { setColorPalette } from "./lib/stores.js";
  import {
    AUTO_PANELS_PER_ROW,
    parsePlotsPerRow,
  } from "./lib/plotLayout.js";
  import {
    getInitialSidebarState,
    watchNarrowViewport,
  } from "./lib/viewport.js";
  import { reconcileSelectedRuns } from "./lib/selection.js";
  import {
    getPageFromPath,
    navigateTo,
    getQueryParam,
    getArtifactSelectionFromUrl,
    setArtifactSelectionParams,
    clearArtifactSelectionParams,
  } from "./lib/router.js";
  import { parseCombinedPlots } from "./lib/dataProcessing.js";
  import Settings from "./pages/Settings.svelte";
  import { initTheme, isDark, onThemeChange } from "./lib/theme.js";
  import { applyUrlTokens } from "./lib/urlTokens.js";
  import {
    registerSnapshotProvider,
    startViewStateBridge,
  } from "./lib/viewState.js";

  function metricFilterFromLegacyMetricsParam(metricsParam) {
    if (!metricsParam) return "";
    const trimmed = metricsParam.trim();
    const parts = trimmed.split(",").map((s) => s.trim()).filter(Boolean);
    if (parts.length === 0) return "";
    const isSimpleToken = (p) => /^[\w./-]+$/.test(p);
    if (parts.every(isSimpleToken)) {
      return parts
        .map((p) => {
          const esc = p.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
          return `^${esc}$`;
        })
        .join("|");
    }
    return trimmed;
  }

  function xAxisParamFromUrl() {
    return getQueryParam("x_axis") || getQueryParam("x-axis");
  }

  initTheme();

  let darkMode = $state(isDark());
  onThemeChange((dark) => { darkMode = dark; });

  let currentPage = $state("metrics");
  let projects = $state([]);
  let selectedProject = $state(null);
  let runs = $state([]);
  let selectedRuns = $state([]);
  let smoothing = $state(10);
  let panelsPerRow = $state(AUTO_PANELS_PER_ROW);
  let mediaPerRow = $state(AUTO_PANELS_PER_ROW);
  let xAxis = $state("step");
  let logScaleX = $state(false);
  let logScaleY = $state(false);
  let metricFilter = $state("");
  let realtimeEnabled = $state(true);
  let showHeaders = $state(true);
  let showComparer = $state(false);
  let filterText = $state("");
  let configFilters = $state([]);

  let filterQuery = $derived.by(() => {
    urlTick;
    return JSON.stringify([
      getQueryParam("project"),
      getQueryParam("run_filter"),
      getQueryParam("config_filter"),
    ]);
  });

  $effect(() => {
    const [project, nameFilter, configFilter] = JSON.parse(filterQuery);
    const fromUrl = selectedProject === project;
    configFilters = fromUrl ? parseConfigFilters(configFilter) : [];
    filterText = fromUrl ? nameFilter ?? "" : "";
  });
  let metricColumns = $state([]);
  let requestedUrlXAxis = $state(null);
  let urlXAxisApplied = $state(false);
  let sidebarOpen = $state(true);
  let sidebarHidden = $state(false);
  let sidebarUserControlled = $state(false);
  let navbarHidden = $state(false);
  let hideEmptyTabs = $state(false);
  let narrowViewport = $state(false);
  let urlTick = $state(0);
  let alerts = $state([]);
  let pollTimer = $state(null);
  let mutationStatus = $state({
    spaces: false,
    allowed: true,
    auth: "local",
  });
  let mutationPollTimer = $state(null);
  let appBootstrapReady = $state(false);
  let logoUrls = $state(DEFAULT_LOGO_URLS);
  let plotOrder = $state([]);
  let combinedPlots = $state([]);
  let tableTruncateLength = $state(250);
  let readOnlySource = $state(null);
  let spaceId = $state(null);
  let availableSystemDevices = $state([]);
  let selectedSystemDevices = $state([]);
  let tabAvailability = $state({});
  let tabAvailabilityRequestId = 0;
  let lastTabAvailabilityRefreshAt = 0;
  let shouldOpenFirstNonEmptyTab = false;
  let openedFirstNonEmptyTab = false;
  const TAB_AVAILABILITY_POLL_INTERVAL_MS = 15000;

  const OPTIONAL_EMPTY_TABS = new Set([
    "system",
    "traces",
    "media",
    "reports",
    "files",
    "artifacts",
  ]);
  const AUTO_OPEN_TAB_ORDER = [
    "metrics",
    "system",
    "traces",
    "media",
    "reports",
    "runs",
    "files",
    "artifacts",
  ];
  let runConfigs = $state({});
  let runConfigsProject = $state(null);
  let artifactSelection = $state(null);
  let artifactsEmpty = $state(false);
  let artifactSelectionProject = $state(null);

  function isSameArtifactSelection(name, version) {
    return (
      artifactSelection?.name === name && artifactSelection?.version === version
    );
  }

  function openArtifactVersion(name, version) {
    if (isSameArtifactSelection(name, version)) return;
    artifactSelection = { name, version };
    setArtifactSelectionParams(name, version, { push: true });
  }

  function runKey(run) {
    return run?.id ?? run?.name;
  }

  function isXAxisAvailable(axis) {
    return axis === "step" || axis === "time" || metricColumns.includes(axis);
  }

  let configMatch = $derived(compileConfigFilter(configFilters));
  let selectedRunIds = $derived(new Set(selectedRuns));
  let selectedRunRecords = $derived(
    filterRunsByConfig(
      filterRunsByName(runs.filter((run) => selectedRunIds.has(runKey(run))), filterText),
      runConfigs, configMatch,
    ),
  );

  function handleNavigate(page) {
    openedFirstNonEmptyTab = true;
    currentPage = page;
    navigateTo(page);
  }

  function isBareDashboardPath() {
    const base = window.__trackio_base || "";
    let pathname = window.location.pathname;
    if (base && pathname.startsWith(base)) {
      pathname = pathname.slice(base.length) || "/";
    }
    pathname = pathname.replace(/\/+$/, "") || "/";
    return pathname === "/";
  }

  function lockedProjectName() {
    return getQueryParam("project") || getQueryParam("selected_project");
  }

  function applyLockedProject() {
    const locked = lockedProjectName();
    if (locked && projects.includes(locked)) {
      selectedProject = locked;
    }
  }

  async function refreshProjects() {
    try {
      const data = await getAllProjects();
      projects = data || [];
      if (projects.length > 0 && !selectedProject) {
        const paramProject = lockedProjectName();
        selectedProject = paramProject && projects.includes(paramProject)
          ? paramProject
          : projects[0];
      }
      applyLockedProject();
    } catch (e) {
      console.error("Failed to load projects:", e);
    }
  }

  async function refreshRunsAndMutation() {
    await refreshRuns();
    await refreshMutationAccess();
  }

  async function refreshRuns() {
    const project = selectedProject;
    if (!project) {
      runs = [];
      selectedRuns = [];
      availableSystemDevices = [];
      selectedSystemDevices = [];
      runConfigs = {};
      runConfigsProject = null;
      return;
    }
    if (project !== runConfigsProject) {
      runConfigs = {};
    }
    try {
      const [data, configs] = await Promise.all([
        getRunsForProject(project),
        getRunConfigs(project).catch(() => null),
      ]);
      if (selectedProject !== project) return;
      const newRuns = [...(data || [])].reverse();

      if (JSON.stringify(runs) !== JSON.stringify(newRuns)) {
        const prevSelected = selectedRuns;
        const prevOrdered = runs.map(runKey);
        runs = newRuns;
        selectedRuns = reconcileSelectedRuns(
          prevSelected,
          newRuns.map(runKey),
          prevOrdered,
        );
      }
      if (configs != null) {
        if (JSON.stringify(runConfigs) !== JSON.stringify(configs)) {
          runConfigs = configs;
        }
        runConfigsProject = project;
      }
    } catch (e) {
      console.error("Failed to load runs:", e);
    }
  }

  async function refreshAlerts() {
    if (!selectedProject) return;
    try {
      const data = await getAlerts(selectedProject, null, null, null);
      alerts = (data || []).slice(-20);
    } catch {
      // ignore
    }
  }

  function initialAvailability() {
    return {
      metrics: false,
      system: false,
      traces: false,
      media: false,
      reports: false,
      runs: false,
      files: false,
      artifacts: false,
    };
  }

  async function refreshTabAvailability({ force = false } = {}) {
    const now = Date.now();
    if (
      !force &&
      now - lastTabAvailabilityRefreshAt < TAB_AVAILABILITY_POLL_INTERVAL_MS
    ) {
      return;
    }
    lastTabAvailabilityRefreshAt = now;
    const requestId = ++tabAvailabilityRequestId;
    if (!selectedProject) {
      tabAvailability = initialAvailability();
      return;
    }

    try {
      const flags = await getTabAvailability(selectedProject);
      if (requestId !== tabAvailabilityRequestId) return;
      const availability = {
        ...initialAvailability(),
        ...flags,
        runs: runs.length > 0,
      };
      tabAvailability = availability;

      if (shouldOpenFirstNonEmptyTab && !openedFirstNonEmptyTab && isBareDashboardPath()) {
        const first = AUTO_OPEN_TAB_ORDER.find((page) => availability[page]);
        if (first && first !== currentPage) {
          currentPage = first;
          navigateTo(first);
        }
        openedFirstNonEmptyTab = true;
      }
    } catch (e) {
      if (requestId !== tabAvailabilityRequestId) return;
      console.error("Failed to load tab availability:", e);
      tabAvailability = initialAvailability();
    }
  }

  function startPolling() {
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(async () => {
      if (!realtimeEnabled) return;
      if (isTabHidden()) return;
      if (isRateLimitCooldownActive()) return;
      await refreshProjects();
      await refreshRuns();
      await refreshAlerts();
      await refreshTabAvailability();
    }, getAppPollIntervalMs());
  }

  async function refreshMutationAccess() {
    try {
      const s = await getRunMutationStatus();
      mutationStatus = {
        spaces: !!s.spaces,
        allowed: !!s.allowed,
        auth: s.auth ?? "none",
      };
    } catch {
      mutationStatus = { spaces: false, allowed: true, auth: "local" };
    }
  }

  function startMutationPolling() {
    if (mutationPollTimer) clearInterval(mutationPollTimer);
    mutationPollTimer = setInterval(() => {
      refreshMutationAccess();
    }, 120000);
  }

  $effect(() => {
    selectedProject;
    availableSystemDevices = [];
    selectedSystemDevices = [];
    refreshRuns();
  });

  $effect(() => {
    urlTick;
    navbarHidden = getQueryParam("navbar") === "hidden";
  });

  $effect(() => {
    if (selectedProject === artifactSelectionProject) return;
    const previous = artifactSelectionProject;
    artifactSelectionProject = selectedProject;
    if (previous == null) return;
    artifactSelection = null;
    clearArtifactSelectionParams();
  });

  $effect(() => {
    urlTick;
    if (currentPage !== "artifacts") return;
    const { name, version } = getArtifactSelectionFromUrl();
    if (!name || version == null) return;
    if (isSameArtifactSelection(name, version)) return;
    artifactSelection = { name, version };
  });

  onMount(() => {
    const sidebarState = getInitialSidebarState(getQueryParam("sidebar"));
    sidebarHidden = sidebarState.hidden;
    sidebarOpen = sidebarState.open;
    sidebarUserControlled = !sidebarState.responsive;

    const stopNarrowViewportWatch = watchNarrowViewport((narrow) => {
      narrowViewport = narrow;
      if (sidebarUserControlled) return;
      sidebarOpen = !narrow;
    });

    const smoothingParam = getQueryParam("smoothing");
    if (smoothingParam) {
      const s = parseInt(smoothingParam, 10);
      if (!Number.isNaN(s)) smoothing = s;
    }

    const plotsPerRow = parsePlotsPerRow(getQueryParam("plots_per_row"));
    if (plotsPerRow !== null) panelsPerRow = plotsPerRow;

    const xAxisParam = xAxisParamFromUrl();
    if (xAxisParam && xAxisParam.trim()) {
      requestedUrlXAxis = xAxisParam.trim();
      xAxis = requestedUrlXAxis;
    } else {
      urlXAxisApplied = true;
    }

    const metricFilterParam = getQueryParam("metric_filter");
    const metricsLegacyParam = getQueryParam("metrics");
    if (metricFilterParam) {
      metricFilter = metricFilterParam;
    } else if (metricsLegacyParam) {
      metricFilter = metricFilterFromLegacyMetricsParam(metricsLegacyParam);
    }

    const combinedPlotsParam = getQueryParam("combined_plots");
    if (combinedPlotsParam) {
      combinedPlots = parseCombinedPlots(combinedPlotsParam);
    }

    if (getQueryParam("accordion") === "hidden") {
      showHeaders = false;
    }

    hideEmptyTabs = getQueryParam("hide_empty_tabs") === "true";

    shouldOpenFirstNonEmptyTab = isBareDashboardPath();
    currentPage = getPageFromPath();

    window.addEventListener("popstate", () => {
      currentPage = getPageFromPath();
      urlTick++;
      applyLockedProject();
    });

    applyUrlTokens();

    const unregisterAppSnapshot = registerSnapshotProvider("app", () => ({
      page: currentPage,
      project: selectedProject,
      space_id: spaceId,
      runs: selectedRunRecords.map((run) => ({
        name: run.name,
        id: run.id ?? null,
      })),
      x_axis: xAxis,
      smoothing,
      log_x: logScaleX,
      log_y: logScaleY,
      metric_filter: metricFilter,
      run_filter: filterText,
      config_filter: configFilters,
      total_runs: runs.length,
    }));
    const stopViewStateBridge = startViewStateBridge();

    (async () => {
      const staticMode = await isStaticMode();

      if (!staticMode) {
        refreshMutationAccess();
        startMutationPolling();
        window.addEventListener("focus", refreshMutationAccess);
      } else {
        realtimeEnabled = false;
        mutationStatus = { spaces: false, allowed: false, auth: "static" };
        readOnlySource = await getReadOnlySource();
      }

      try {
        try {
          const settings = await getSettings();
          if (settings) {
            if (settings.logo_urls) logoUrls = settings.logo_urls;
            if (settings.color_palette) setColorPalette(settings.color_palette);
            if (settings.plot_order) plotOrder = settings.plot_order;
            if (settings.combined_plots && !getQueryParam("combined_plots")) {
              combinedPlots = parseCombinedPlots(settings.combined_plots);
            }
            if (settings.table_truncate_length) tableTruncateLength = settings.table_truncate_length;
            if (settings.media_dir) setMediaDir(settings.media_dir);
            if (settings.space_id) spaceId = settings.space_id;
          }
        } catch {
          // settings endpoint may not be available
        }
        await refreshProjects();
        await refreshRuns();

        await refreshAlerts();
        await refreshTabAvailability({ force: true });
      } catch (e) {
        console.error("Failed to load projects:", e);
      } finally {
        appBootstrapReady = true;
      }

      if (!staticMode) {
        startPolling();
      }
    })();

    return () => {
      if (pollTimer) clearInterval(pollTimer);
      if (mutationPollTimer) clearInterval(mutationPollTimer);
      window.removeEventListener("focus", refreshMutationAccess);
      stopNarrowViewportWatch();
      stopViewStateBridge();
      unregisterAppSnapshot();
    };
  });

  let projectLocked = $derived.by(() => {
    urlTick;
    const n = lockedProjectName();
    return !!(n && projects.includes(n));
  });

  $effect(() => {
    projects;
    urlTick;
    if (projectLocked) applyLockedProject();
  });

  $effect(() => {
    selectedProject;
    runs;
    if (appBootstrapReady) refreshTabAvailability({ force: true });
  });

  $effect(() => {
    if (urlXAxisApplied || !requestedUrlXAxis) return;
    if (isXAxisAvailable(requestedUrlXAxis)) {
      xAxis = requestedUrlXAxis;
      urlXAxisApplied = true;
    } else if (metricColumns.length > 0) {
      xAxis = "step";
      urlXAxisApplied = true;
    }
  });

  let urlRunsFromQueryApplied = $state(false);

  $effect(() => {
    if (urlRunsFromQueryApplied) return;
    if (!appBootstrapReady) return;
    if (!selectedProject) return;
    const runIdsParam = getQueryParam("run_ids");
    const runsParam = getQueryParam("runs");
    if (runIdsParam == null && !runsParam) {
      urlRunsFromQueryApplied = true;
      return;
    }
    if (!runs.length) {
      urlRunsFromQueryApplied = true;
      return;
    }
    let wanted;
    if (runIdsParam != null) {
      const ids = runIdsParam.split(",").map((s) => s.trim()).filter(Boolean);
      const validKeys = new Set(runs.map((r) => runKey(r)));
      wanted = ids.filter((id) => validKeys.has(id));
    } else {
      const names = runsParam.split(",").map((s) => s.trim()).filter(Boolean);
      const wantedNames = new Set(names);
      wanted = runs.filter((r) => wantedNames.has(r.name)).map((r) => runKey(r));
    }
    if (runIdsParam != null || wanted.length) {
      selectedRuns = wanted;
    }
    urlRunsFromQueryApplied = true;
  });

  let showSidebar = $derived(
    currentPage === "metrics" ||
      currentPage === "traces" ||
      currentPage === "system" ||
      currentPage === "media" ||
      currentPage === "reports" ||
      currentPage === "runs" ||
      currentPage === "run-detail" ||
      currentPage === "files"
  );

  let sidebarVariant = $derived(
    currentPage === "runs" || currentPage === "files" ? "compact" : "full"
  );

  function markSidebarUserControlled() {
    sidebarUserControlled = true;
  }
</script>

<div class="app">
  {#if showSidebar && !sidebarHidden}
    <Sidebar
      bind:open={sidebarOpen}
      onToggle={markSidebarUserControlled}
      variant={sidebarVariant}
      {currentPage}
      spacesMode={mutationStatus.spaces}
      runMutationAllowed={mutationStatus.allowed}
      mutationAuth={mutationStatus.auth}
      {readOnlySource}
      {projects}
      projectLocked={projectLocked}
      bind:selectedProject
      {runs}
      {runConfigs}
      bind:selectedRuns
      bind:smoothing
      bind:panelsPerRow
      bind:mediaPerRow
      bind:xAxis
      bind:logScaleX
      bind:logScaleY
      bind:metricFilter
      bind:realtimeEnabled
      bind:showHeaders
      bind:showComparer
      bind:configFilters
      bind:filterText
      {metricColumns}
      {availableSystemDevices}
      bind:selectedSystemDevices
      {spaceId}
      {logoUrls}
      {darkMode}
    />
  {/if}

  {#if currentPage === "artifacts" && !sidebarHidden}
    <ArtifactsSidebar
      bind:open={sidebarOpen}
      onToggle={markSidebarUserControlled}
      {projects}
      bind:project={selectedProject}
      projectLocked={projectLocked}
      {logoUrls}
      {darkMode}
      bind:selection={artifactSelection}
      bind:empty={artifactsEmpty}
    />
  {/if}

  <div class="main">
    {#if !navbarHidden}
      <Navbar
        {currentPage}
        {tabAvailability}
        optionalEmptyTabs={OPTIONAL_EMPTY_TABS}
        hideEmptyTabs={hideEmptyTabs || narrowViewport}
        onNavigate={handleNavigate}
      />
    {/if}

    <div class="page-content">
      {#if currentPage === "metrics"}
        <Metrics
          project={selectedProject}
          selectedRuns={selectedRunRecords}
          allRuns={runs}
          {runConfigs}
          {smoothing}
          {panelsPerRow}
          {xAxis}
          {logScaleX}
          {logScaleY}
          {metricFilter}
          {showHeaders}
          {showComparer}
          {appBootstrapReady}
          {plotOrder}
          {combinedPlots}
          {realtimeEnabled}
          bind:metricColumns
        />
      {:else if currentPage === "traces"}
        <Traces
          project={selectedProject}
          selectedRuns={selectedRunRecords}
        />
      {:else if currentPage === "system"}
        <SystemMetrics
          project={selectedProject}
          selectedRuns={selectedRunRecords}
          allRuns={runs}
          {runConfigs}
          {smoothing}
          {panelsPerRow}
          {showComparer}
          {showHeaders}
          {logScaleX}
          {logScaleY}
          {metricFilter}
          {appBootstrapReady}
          {realtimeEnabled}
          bind:availableDevices={availableSystemDevices}
          bind:selectedDevices={selectedSystemDevices}
        />
      {:else if currentPage === "media"}
        <Media
          project={selectedProject}
          selectedRuns={selectedRunRecords}
          allRuns={runs}
          {tableTruncateLength}
          panelsPerRow={mediaPerRow}
        />
      {:else if currentPage === "reports"}
        <Reports project={selectedProject} selectedRuns={selectedRunRecords} />
      {:else if currentPage === "runs"}
        <Runs
          project={selectedProject}
          {runs}
          {filterText}
          {configFilters}
          {runConfigs}
          onRunsChanged={refreshRunsAndMutation}
          runMutationAllowed={mutationStatus.allowed}
        />
      {:else if currentPage === "run-detail"}
        <RunDetail project={selectedProject} />
      {:else if currentPage === "files"}
        <Files project={selectedProject} />
      {:else if currentPage === "artifacts"}
        <ArtifactsDetail
          project={selectedProject}
          selection={artifactSelection}
          empty={artifactsEmpty}
          onOpenVersion={openArtifactVersion}
        />
      {:else if currentPage === "settings"}
        <Settings
          {spaceId}
          selectedProject={selectedProject}
          {projects}
          writeAccess={mutationStatus}
          onWriteTokenSaved={refreshMutationAccess}
        />
      {/if}
    </div>
  </div>

  <AlertPanel {alerts} />
</div>

<style>
  :global(*) {
    margin: 0;
    padding: 0;
    box-sizing: border-box;
  }

  :global(body) {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto,
      "Helvetica Neue", Arial, sans-serif;
    background: var(--background-fill-primary, #fff);
    color: var(--body-text-color, #1f2937);
    font-size: var(--text-md, 14px);
    -webkit-font-smoothing: antialiased;
  }

  .app {
    display: flex;
    height: 100vh;
    overflow: hidden;
  }

  .main {
    flex: 1;
    display: flex;
    flex-direction: column;
    overflow: hidden;
    min-width: 0;
  }

  .page-content {
    flex: 1;
    overflow: hidden;
    display: flex;
    background: var(--bg-primary);
  }
</style>
