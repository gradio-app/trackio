import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mount, unmount } from "svelte";
import Metrics from "./Metrics.svelte";
import { getLogsBatch } from "../lib/api.js";
import { parseCombinedPlots } from "../lib/dataProcessing.js";

const { plots } = vi.hoisted(() => ({ plots: [] }));

vi.mock("../components/LinePlot.svelte", () => ({
  default: (_anchor, props) => {
    plots.push(props);
  },
}));
vi.mock("../components/BarPlot.svelte", () => ({ default: () => {} }));
vi.mock("../components/HistogramPlot.svelte", () => ({ default: () => {} }));
vi.mock("../lib/api.js", () => ({
  getLogsBatch: vi.fn(),
}));

const runs = [
  { id: "id-a", name: "run-a" },
  { id: "id-b", name: "run-b" },
];
const logs = Array.from({ length: 20 }, (_, i) => ({
  step: i,
  timestamp: new Date(Date.UTC(2026, 0, 1, 0, 0, i)).toISOString(),
  "train/loss": 20 - i,
  "eval/loss": 30 - i,
  "eval/accuracy": i / 20,
}));

let component;
let target;

async function render(props = {}) {
  component = mount(Metrics, {
    target,
    props: {
      project: "demo",
      selectedRuns: runs,
      allRuns: runs,
      appBootstrapReady: true,
      realtimeEnabled: false,
      ...props,
    },
  });
  await vi.waitFor(() => expect(plots.length).toBeGreaterThan(0));
}

beforeEach(() => {
  vi.resetAllMocks();
  plots.length = 0;
  target = document.createElement("div");
  document.body.appendChild(target);
  getLogsBatch.mockResolvedValue(
    runs.map((run) => ({ run: run.name, run_id: run.id, logs })),
  );
});

afterEach(async () => {
  if (component) await unmount(component);
  component = null;
  target.remove();
});

describe("Metrics combined plots", () => {
  it("renders only per-metric charts when no combined plots are configured", async () => {
    await render();

    expect(plots.map((p) => p.y).sort()).toEqual([
      "eval/accuracy",
      "eval/loss",
      "train/loss",
    ]);
    expect(target.querySelector(".combined-plot")).toBeNull();
  });

  it("adds one chart with a series per run and metric, keeping per-metric charts", async () => {
    await render({
      combinedPlots: parseCombinedPlots("loss=train/loss,eval/loss;none=missing/*"),
    });

    const combined = plots.filter((p) => p.y === "value");
    expect(combined).toHaveLength(1);
    const plot = combined[0];
    expect(plot.title).toBe("loss");
    expect(plot.colorField).toBe("series_key");
    expect(plot.colorDisplayField).toBe("run");
    expect(plot.dashField).toBe("metric");
    expect(plot.dashOrder).toEqual(["train/loss", "eval/loss"]);
    expect(plot.yExtent).toEqual([1, 30]);

    const series = new Set(
      plot.data.map((r) => `${r.run}|${r.metric}|${r.data_type}`),
    );
    expect(series).toEqual(
      new Set(
        ["run-a", "run-b"].flatMap((run) =>
          ["train/loss", "eval/loss"].flatMap((metric) =>
            ["original", "smoothed"].map((type) => `${run}|${metric}|${type}`),
          ),
        ),
      ),
    );
    expect(plots.filter((p) => p.y !== "value").map((p) => p.y).sort()).toEqual([
      "eval/accuracy",
      "eval/loss",
      "train/loss",
    ]);
  });
});
