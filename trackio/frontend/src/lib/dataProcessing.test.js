import { describe, expect, test } from "vitest";
import {
  computeMetricPlotData,
  downsample,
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

describe("system metrics smoothing", () => {
  const logs = Array.from({ length: 20 }, (_, i) => ({
    timestamp: new Date(Date.UTC(2026, 0, 1, 0, 0, i)).toISOString(),
    "cpu/utilization": i % 2 === 0 ? 0 : 100,
    ...(i % 2 === 0 ? { "gpu/0/utilization": i } : {}),
  }));
  const run = { id: "run-id", name: "run-name" };

  test("adds a smoothed series on the time axis for timestamp-only logs", () => {
    const { rows, xColumn } = processRunData(logs, run, 10, "time", false, false);
    expect(xColumn).toBe("time");

    const { data, yExtent } = computeMetricPlotData(
      rows,
      "time",
      "cpu/utilization",
      null,
    );
    const originals = data.filter((r) => r.data_type === "original");
    const smoothed = data.filter((r) => r.data_type === "smoothed");
    expect(originals.length).toBe(20);
    expect(smoothed.length).toBe(20);
    expect(smoothed.map((r) => r.time)).toEqual(originals.map((r) => r.time));
    expect(smoothed.every((r) => r.series_key === "run-id")).toBe(true);
    expect(yExtent).toEqual([0, 100]);
    const mid = smoothed[10]["cpu/utilization"];
    expect(mid).toBeGreaterThan(40);
    expect(mid).toBeLessThan(60);
  });

  test("smooths sparse device metrics only where they were logged", () => {
    const { rows } = processRunData(logs, run, 10, "time", false, false);
    const { data } = computeMetricPlotData(
      rows,
      "time",
      "gpu/0/utilization",
      null,
    );
    expect(data.filter((r) => r.data_type === "smoothed").length).toBe(10);
  });

  test("zero smoothing leaves only the original series", () => {
    const { rows } = processRunData(logs, run, 0, "time", false, false);
    expect(rows.length).toBe(20);
    expect(rows.every((r) => r.data_type === "original")).toBe(true);
  });
});
