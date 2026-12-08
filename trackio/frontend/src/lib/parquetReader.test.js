import { describe, expect, it } from "vitest";
import { decodeTrackioRows, payloadEntries } from "./parquetReader.js";

const STRUCTURAL = new Set(["id", "run_id", "step"]);

describe("decodeTrackioRows", () => {
  it("leaves rows from files without Trackio metadata untouched", () => {
    const rows = [{ id: 1, run_id: "r", step: 0, lr: "0.1" }];
    expect(decodeTrackioRows(rows, null)).toEqual([
      { id: 1, run_id: "r", step: 0, lr: "0.1" },
    ]);
    expect(payloadEntries(rows[0], STRUCTURAL)).toEqual([["lr", "0.1"]]);
  });

  it("parses JSON-encoded columns back into their values", () => {
    const rows = decodeTrackioRows(
      [
        { id: 1, run_id: "r", step: 0, lr: "0.1", loss: 1 },
        { id: 2, run_id: "r", step: 1, lr: '"auto"', loss: null },
        { id: 3, run_id: "r", step: 2, lr: null, loss: 0.5 },
      ],
      { key_columns: {}, json_columns: ["lr"], null_keys_column: null },
    );
    expect(rows.map((row) => row.lr)).toEqual([0.1, "auto", null]);
    expect(rows.map((row) => row.loss)).toEqual([1, null, 0.5]);
  });

  it("drops the explicit-null list column", () => {
    const rows = decodeTrackioRows(
      [{ id: 1, run_id: "r", step: 0, loss: 1, __trackio_null_keys__: ["note"] }],
      {
        key_columns: {},
        json_columns: [],
        null_keys_column: "__trackio_null_keys__",
      },
    );
    expect(payloadEntries(rows[0], STRUCTURAL)).toEqual([["loss", 1]]);
  });

  it("restores keys that collide with structural columns", () => {
    const rows = decodeTrackioRows(
      [{ id: 1, run_id: "r", step: 0, __trackio_key__run_id: 3.5, loss: 1 }],
      {
        key_columns: { __trackio_key__run_id: "run_id" },
        json_columns: [],
        null_keys_column: null,
      },
    );
    expect(rows[0].run_id).toBe("r");
    expect(payloadEntries(rows[0], STRUCTURAL)).toEqual([
      ["run_id", 3.5],
      ["loss", 1],
    ]);
  });
});
