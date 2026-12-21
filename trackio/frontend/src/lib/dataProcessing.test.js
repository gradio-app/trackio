import { describe, expect, test } from "vitest";
import {
  computeMetricPlotData,
  downsample,
  originalRowsToCSV,
  processRunData,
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
