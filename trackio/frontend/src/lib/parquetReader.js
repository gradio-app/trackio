import { parquetMetadata, parquetRead } from "hyparquet";

const cache = new Map();

function coerceBigInts(row) {
  const out = {};
  for (const key in row) {
    const v = row[key];
    out[key] = typeof v === "bigint" ? Number(v) : v;
  }
  return out;
}

const TRACKIO_METADATA_KEY = "trackio";
const rowKeyColumns = new WeakMap();

function readTrackioLayout(buffer) {
  const entries = parquetMetadata(buffer).key_value_metadata ?? [];
  const entry = entries.find((item) => item.key === TRACKIO_METADATA_KEY);
  if (!entry?.value) return null;
  try {
    return JSON.parse(entry.value);
  } catch {
    return null;
  }
}

/**
 * Undoes the encodings Trackio's parquet export records in the file's schema
 * metadata: columns stored as JSON strings because their values had mixed
 * types are parsed back, and the per-row list of explicitly-null keys is
 * dropped (a null cell and a missing key read the same here). Escaped column
 * names are kept on the row, since the original key can collide with a
 * structural column; `payloadEntries` restores them.
 */
export function decodeTrackioRows(rows, layout) {
  if (!layout) return rows;
  const jsonColumns = layout.json_columns ?? [];
  const nullKeysColumn = layout.null_keys_column ?? null;
  const keyColumns = layout.key_columns ?? {};
  const hasKeyColumns = Object.keys(keyColumns).length > 0;
  for (const row of rows) {
    for (const column of jsonColumns) {
      const value = row[column];
      if (typeof value !== "string") continue;
      try {
        row[column] = JSON.parse(value);
      } catch {
        row[column] = value;
      }
    }
    if (nullKeysColumn !== null) delete row[nullKeysColumn];
    if (hasKeyColumns) rowKeyColumns.set(row, keyColumns);
  }
  return rows;
}

/**
 * The `[key, value]` pairs a row holds besides its structural columns, under
 * the keys the user logged.
 */
export function payloadEntries(row, structuralKeys) {
  const keyColumns = rowKeyColumns.get(row);
  const entries = [];
  for (const [column, value] of Object.entries(row)) {
    if (keyColumns && Object.hasOwn(keyColumns, column)) {
      entries.push([keyColumns[column], value]);
    } else if (!structuralKeys.has(column)) {
      entries.push([column, value]);
    }
  }
  return entries;
}

export async function readParquet(url, headers = {}, signal) {
  if (cache.has(url)) return cache.get(url);

  const resp = await fetch(url, { headers, signal });
  if (!resp.ok) {
    if (resp.status === 404) {
      cache.set(url, []);
      return [];
    }
    throw new Error(`Failed to fetch ${url}: ${resp.status}`);
  }

  const buffer = await resp.arrayBuffer();
  let rows = [];
  await parquetRead({
    file: buffer,
    rowFormat: "object",
    onComplete: (data) => {
      rows = data.map(coerceBigInts);
    },
  });
  rows = decodeTrackioRows(rows, readTrackioLayout(buffer));

  cache.set(url, rows);
  return rows;
}

export function clearCache() {
  cache.clear();
}
