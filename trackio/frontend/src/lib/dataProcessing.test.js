import { describe, expect, test } from "vitest";
import {
  computeCombinedPlotData,
  computeMetricPlotData,
  downsample,
  parseCombinedPlots,
  originalRowsToCSV,
  processRunData,
  resolveCombinedPlots,
} from "./dataProcessing.js";

describe("processRunData smoothing", () => {
  test("does not fabricate values for rows that did not log the metric", () => {
    const logs = [
      { step: 0, "train/loss": 1.0 },
      { step: 0, "train/loss": 1.1 },
      { step: 0, "train/loss": 0.9 },
      { step: 0, epoch: 0, "train/avg_loss": 1.0 },
      { step: 1, "train/loss": 0.8 },
      { step: 1, "train/loss": 0.7 },
      { step: 1, "train/loss": 0.75 },
      { step: 1, epoch: 1, "train/avg_loss": 0.75 },
    ];

    const { rows } = processRunData(logs, "run-1", 10, "step", false, false);

    const epochSmoothed = rows.filter(
      (r) => r.data_type === "smoothed" && r.epoch != null,
    );
    expect(epochSmoothed.length).toBe(2);
    expect(epochSmoothed.map((r) => r.step).sort()).toEqual([0, 1]);
  });

  test("computeMetricPlotData returns one point per logged epoch", () => {
    const logs = [
      { step: 0, "train/loss": 1.0 },
      { step: 0, "train/loss": 1.1 },
      { step: 0, epoch: 0 },
      { step: 1, "train/loss": 0.8 },
      { step: 1, "train/loss": 0.7 },
      { step: 1, epoch: 1 },
      { step: 2, "train/loss": 0.6 },
      { step: 2, epoch: 2 },
    ];
    const { rows } = processRunData(logs, "run-1", 10, "step", false, false);
    const { data } = computeMetricPlotData(rows, "step", "epoch", null);
    const originals = data.filter((r) => r.data_type === "original");
    const smoothed = data.filter((r) => r.data_type === "smoothed");
    expect(originals.length).toBe(3);
    expect(smoothed.length).toBe(3);
  });

  test("dense metrics are still smoothed across all rows", () => {
    const logs = [
      { step: 0, loss: 1.0 },
      { step: 1, loss: 0.9 },
      { step: 2, loss: 0.8 },
      { step: 3, loss: 0.7 },
      { step: 4, loss: 0.6 },
    ];
    const { rows } = processRunData(logs, "run-1", 3, "step", false, false);
    const smoothed = rows.filter((r) => r.data_type === "smoothed");
    expect(smoothed.length).toBe(5);
    expect(smoothed.every((r) => typeof r.loss === "number")).toBe(true);
  });

  test("falls back to step when a requested custom x-axis is unavailable", () => {
    const logs = [
      { step: 0, loss: 1.0 },
      { step: 1, loss: 0.9 },
    ];

    const result = processRunData(
      logs,
      "run-1",
      0,
      "missing_axis",
      false,
      false,
    );

    expect(result.xColumn).toBe("step");
  });

  test("keeps downsampled bins stable as points are appended", () => {
    let previousSteps;
    for (let length = 500; length <= 504; length += 1) {
      const rows = Array.from({ length }, (_, step) => ({
        step,
        value: step,
        series_key: "run-1",
      }));
      const result = downsample(
        rows,
        "step",
        "value",
        "series_key",
        null,
      );
      const steps = new Set(result.data.map((row) => row.step));

      if (previousSteps) {
        const changed = [
          ...[...steps].filter((step) => !previousSteps.has(step)),
          ...[...previousSteps].filter((step) => !steps.has(step)),
        ];
        expect(changed.length).toBeLessThanOrEqual(2);
      }
      previousSteps = steps;
    }
  });
});

describe("processRunData log-scale time axis", () => {
  test("keeps zero and subsecond elapsed times in order", () => {
    const start = Date.UTC(2026, 0, 1);
    const logs = [0, 50, 100, 500, 1000, 10000].map((ms) => ({
      timestamp: new Date(start + ms).toISOString(),
      "cpu/utilization": 1,
    }));

    const { rows, xColumn } = processRunData(logs, "run-1", 0, "time", true, false);

    expect(xColumn).toBe("time");
    const times = rows.map((r) => r.time);
    expect(times[0]).toBe(0);
    for (let i = 1; i < times.length; i++) {
      expect(times[i]).toBeGreaterThan(times[i - 1]);
    }
    expect(times[4]).toBeCloseTo(Math.log10(2));
  });
});

describe("combined plots", () => {
  test("parses named charts, unnamed charts and ignores empty entries", () => {
    expect(
      parseCombinedPlots(
        " loss = train/loss , eval/loss ;; eval/acc,baseline/* ; empty= ;",
      ),
    ).toEqual([
      { name: "loss", patterns: ["train/loss", "eval/loss"] },
      { name: "eval/acc, baseline/*", patterns: ["eval/acc", "baseline/*"] },
    ]);
    expect(parseCombinedPlots("")).toEqual([]);
    expect(parseCombinedPlots(undefined)).toEqual([]);
  });

  test("resolves patterns to logged metrics in declared order", () => {
    const metrics = ["baseline/b", "baseline/a", "eval/loss", "train/loss", "lr"];
    const plots = parseCombinedPlots(
      "loss=train/loss,eval/loss,train/*;refs=baseline/*;missing=nope/*",
    );

    expect(resolveCombinedPlots(plots, metrics)).toEqual([
      { name: "loss", metrics: ["train/loss", "eval/loss"] },
      { name: "refs", metrics: ["baseline/a", "baseline/b"] },
    ]);
  });

  test("metric filter keeps a chart when its name or a member matches", () => {
    const metrics = ["eval/loss", "train/loss", "eval/acc", "baseline/acc"];
    const plots = parseCombinedPlots(
      "loss=train/loss,eval/loss;accuracy=eval/acc,baseline/acc",
    );

    expect(resolveCombinedPlots(plots, metrics, "^train").map((p) => p.name)).toEqual([
      "loss",
    ]);
    expect(
      resolveCombinedPlots(plots, metrics, "accuracy").map((p) => p.metrics),
    ).toEqual([["eval/acc", "baseline/acc"]]);
    expect(resolveCombinedPlots(plots, metrics, "zzz")).toEqual([]);
  });

  function twoRunMaster(smoothing) {
    const rows = [];
    for (const run of [
      { id: "id-a", name: "run-a" },
      { id: "id-b", name: "run-b" },
    ]) {
      const logs = Array.from({ length: 10 }, (_, i) => ({
        step: i,
        "train/loss": 10 - i,
        ...(i % 5 === 0 ? { "eval/loss": 20 - i } : {}),
        ...(i === 0 ? { "baseline/loss": 3 } : {}),
      }));
      rows.push(...processRunData(logs, run, smoothing, "step", false, false).rows);
    }
    return rows;
  }

  test("shapes one series per run and metric on a shared value axis", () => {
    const result = computeCombinedPlotData(
      twoRunMaster(0),
      "step",
      ["train/loss", "eval/loss"],
      null,
    );

    const counts = {};
    for (const row of result.data) {
      const key = `${row.series_key}|${row.run}|${row.metric}`;
      counts[key] = (counts[key] ?? 0) + 1;
    }
    expect(counts).toEqual({
      "id-a|run-a|train/loss": 10,
      "id-a|run-a|eval/loss": 2,
      "id-b|run-b|train/loss": 10,
      "id-b|run-b|eval/loss": 2,
    });
    expect(result.yExtent).toEqual([1, 20]);
    expect(Object.keys(result.data[0]).sort()).toEqual([
      "data_type",
      "metric",
      "run",
      "series_key",
      "step",
      "value",
    ]);
    expect(result.singlePointMetrics).toEqual([]);
  });

  test("keeps smoothed and original rows for every series", () => {
    const result = computeCombinedPlotData(
      twoRunMaster(5),
      "step",
      ["train/loss", "eval/loss"],
      null,
    );

    const types = {};
    for (const row of result.data) {
      const key = `${row.series_key}|${row.metric}|${row.data_type}`;
      types[key] = (types[key] ?? 0) + 1;
    }
    expect(types["id-a|train/loss|original"]).toBe(10);
    expect(types["id-a|train/loss|smoothed"]).toBe(10);
    expect(types["id-b|eval/loss|original"]).toBe(2);
    expect(types["id-b|eval/loss|smoothed"]).toBe(2);
    expect(result.yExtent).toEqual([1, 20]);
  });

  test("clips each series to the zoom range with one point of padding", () => {
    const result = computeCombinedPlotData(
      twoRunMaster(0),
      "step",
      ["train/loss", "eval/loss"],
      [3, 4],
    );

    const steps = (metric) =>
      result.data
        .filter((r) => r.series_key === "id-a" && r.metric === metric)
        .map((r) => r.step);
    expect(steps("train/loss")).toEqual([2, 3, 4, 5]);
    expect(steps("eval/loss")).toEqual([0, 5]);
    expect(result.yExtent).toEqual([5, 20]);
  });

  test("downsamples each run and metric series independently", () => {
    const logs = Array.from({ length: 2000 }, (_, i) => ({
      step: i,
      dense: i % 2 === 0 ? 0 : 1,
      ...(i % 100 === 0 ? { sparse: 5 } : {}),
    }));
    const master = processRunData(logs, "run-1", 0, "step", false, false).rows;

    const result = computeCombinedPlotData(master, "step", ["dense", "sparse"], null);

    const dense = result.data.filter((r) => r.metric === "dense");
    const sparse = result.data.filter((r) => r.metric === "sparse");
    expect(dense.length).toBeLessThan(500);
    expect(new Set(dense.map((r) => r.value))).toEqual(new Set([0, 1]));
    expect(sparse.length).toBe(20);
  });

  test("reports metrics that have a single point in every run", () => {
    const result = computeCombinedPlotData(
      twoRunMaster(0),
      "step",
      ["train/loss", "baseline/loss"],
      null,
    );

    expect(result.singlePointMetrics).toEqual(["baseline/loss"]);
    expect(result.data.filter((r) => r.metric === "baseline/loss").length).toBe(2);
  });

  test("returns no data when none of the metrics were logged", () => {
    expect(computeCombinedPlotData(twoRunMaster(0), "step", ["nope"], null)).toEqual({
      data: [],
      yExtent: undefined,
      singlePointMetrics: [],
    });
  });
});

describe("line chart CSV export", () => {
  function chartCSV(logs, smoothing, xAxis, logScaleX, logScaleY, metric) {
    const { rows, xColumn } = processRunData(
      logs,
      "demo",
      smoothing,
      xAxis,
      logScaleX,
      logScaleY,
    );
    const { data } = computeMetricPlotData(rows, xColumn, metric, null);
    return originalRowsToCSV(data);
  }

  const logs = [
    { step: 1, loss: 0.1 },
    { step: 10, loss: 1 },
    { step: 100, loss: 10 },
  ];
  const linearCSV = [
    "step,loss,series_key,run",
    "1,0.1,demo,demo",
    "10,1,demo,demo",
    "100,10,demo,demo",
  ].join("\n");

  test.each([
    [false, false],
    [true, false],
    [false, true],
    [true, true],
  ])("keeps source values with log X %s and log Y %s", (logX, logY) => {
    expect(chartCSV(logs, 0, "step", logX, logY, "loss")).toBe(linearCSV);
  });

  test("log scales still transform the plotted values", () => {
    const { rows, xColumn } = processRunData(logs, "demo", 0, "step", true, true);
    const { data } = computeMetricPlotData(rows, xColumn, "loss", null);
    expect(data.map((r) => [r.step, r.loss])).toEqual([
      [0, -1],
      [1, 0],
      [2, 1],
    ]);
  });

  test("keeps nonpositive source values that log scaling cannot invert", () => {
    const nonpositive = [
      { step: 0, loss: -5 },
      { step: 1, loss: 0 },
      { step: 2, loss: 1 },
    ];
    expect(chartCSV(nonpositive, 0, "step", true, true, "loss")).toBe(
      [
        "step,loss,series_key,run",
        "0,-5,demo,demo",
        "1,0,demo,demo",
        "2,1,demo,demo",
      ].join("\n"),
    );
  });

  test("keeps source values for a custom x-axis and with smoothing on", () => {
    const custom = [
      { step: 0, epoch: 1, loss: 0.1 },
      { step: 1, epoch: 10, loss: 1 },
      { step: 2, epoch: 100, loss: 10 },
      { step: 3, epoch: 1000, loss: 100 },
    ];
    const expected = [
      "epoch,loss,series_key,run",
      "1,0.1,demo,demo",
      "10,1,demo,demo",
      "100,10,demo,demo",
      "1000,100,demo,demo",
    ].join("\n");
    expect(chartCSV(custom, 0, "epoch", true, true, "loss")).toBe(expected);
    expect(chartCSV(custom, 3, "epoch", true, true, "loss")).toBe(expected);
    expect(chartCSV(custom, 3, "epoch", false, false, "loss")).toBe(expected);
  });

  test("keeps source values through downsampling", () => {
    const many = Array.from({ length: 2000 }, (_, i) => ({
      step: i + 1,
      loss: (i % 7) + 1,
    }));
    const linear = chartCSV(many, 0, "step", false, false, "loss").split("\n");
    const logY = chartCSV(many, 0, "step", false, true, "loss").split("\n");
    expect(logY.length).toBeLessThan(many.length);
    expect(logY).toEqual(linear);
  });

  test("returns null when there is nothing to export", () => {
    expect(originalRowsToCSV([])).toBeNull();
    expect(originalRowsToCSV([{ step: 1, loss: 2, data_type: "smoothed" }])).toBeNull();
  });
});

describe("combined chart CSV export", () => {
  test("keeps the logged values when log scales are on", () => {
    const logs = [
      { step: 1, "train/loss": 0.1, "eval/loss": 1 },
      { step: 10, "train/loss": 1, "eval/loss": 10 },
      { step: 100, "train/loss": 10, "eval/loss": 100 },
    ];
    const csvs = [false, true].map((log) => {
      const { rows, xColumn } = processRunData(logs, "demo", 0, "step", log, log);
      const { data } = computeCombinedPlotData(
        rows,
        xColumn,
        ["train/loss", "eval/loss"],
        null,
      );
      return originalRowsToCSV(data);
    });

    expect(csvs[1]).toBe(csvs[0]);
    expect(csvs[0].split("\n").slice(1).sort()).toEqual(
      [
        "1,0.1,demo,demo,train/loss",
        "10,1,demo,demo,train/loss",
        "100,10,demo,demo,train/loss",
        "1,1,demo,demo,eval/loss",
        "10,10,demo,demo,eval/loss",
        "100,100,demo,demo,eval/loss",
      ].sort(),
    );
  });
});
