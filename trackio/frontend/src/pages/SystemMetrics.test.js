import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mount, unmount } from "svelte";
import SystemMetrics from "./SystemMetrics.svelte";
import { getSystemLogsBatch } from "../lib/api.js";

const { plots } = vi.hoisted(() => ({ plots: [] }));

vi.mock("../components/LinePlot.svelte", () => ({
  default: (_anchor, props) => {
    plots.push(props);
  },
}));
vi.mock("../lib/api.js", () => ({
  getSystemLogs: vi.fn(),
  getSystemLogsBatch: vi.fn(),
}));

const run = { id: "run-id", name: "run-name" };
const logs = Array.from({ length: 20 }, (_, i) => ({
  timestamp: new Date(Date.UTC(2026, 0, 1, 0, 0, i)).toISOString(),
  "cpu/utilization": i % 2 === 0 ? 0 : 100,
  "gpu/0/utilization": i,
  "gpu/1/utilization": 2 * i,
}));

let component;
let target;

async function render(props = {}) {
  component = mount(SystemMetrics, {
    target,
    props: {
      project: "demo",
      selectedRuns: [run],
      allRuns: [run],
      appBootstrapReady: true,
      realtimeEnabled: false,
      ...props,
    },
  });
  await vi.waitFor(() => expect(getSystemLogsBatch).toHaveBeenCalled());
}

function countByType(plot) {
  const counts = { original: 0, smoothed: 0 };
  for (const row of plot.data) counts[row.data_type] += 1;
  return counts;
}

beforeEach(() => {
  vi.resetAllMocks();
  plots.length = 0;
  target = document.createElement("div");
  document.body.appendChild(target);
  getSystemLogsBatch.mockResolvedValue([{ run: run.name, run_id: run.id, logs }]);
});

afterEach(async () => {
  if (component) await unmount(component);
  component = null;
  target.remove();
});

describe("System Metrics smoothing", () => {
  it("passes original and smoothed points to the direct and comparison plots", async () => {
    await render({ smoothing: 10 });
    await vi.waitFor(() => expect(plots).toHaveLength(2));

    const [direct, comparison] = plots;
    expect(direct.y).toBe("cpu/utilization");
    expect(direct.x).toBe("time");
    expect(countByType(direct)).toEqual({ original: 20, smoothed: 20 });
    expect(comparison.dashField).toBe("device");
    expect(countByType(comparison)).toEqual({ original: 40, smoothed: 40 });
  });

  it("passes only original points when smoothing is zero", async () => {
    await render({ smoothing: 0 });
    await vi.waitFor(() => expect(plots).toHaveLength(2));

    const [direct, comparison] = plots;
    expect(countByType(direct)).toEqual({ original: 20, smoothed: 0 });
    expect(countByType(comparison)).toEqual({ original: 40, smoothed: 0 });
  });

  it("explains when the metric filter matches nothing", async () => {
    await render({ metricFilter: "^loss$" });
    await vi.waitFor(() =>
      expect(target.textContent).toContain("No system metrics match the filter"),
    );
    expect(plots).toHaveLength(0);
  });
});
