import { readFile } from "node:fs/promises";
import path from "node:path";
import { pathToFileURL } from "node:url";

const [frontendDir, exportDir, run] = process.argv.slice(2);

globalThis.fetch = async (url) => {
  const name = String(url).split("/resolve/")[1];
  try {
    const data = await readFile(path.join(exportDir, name));
    const body = data.buffer.slice(data.byteOffset, data.byteOffset + data.byteLength);
    return {
      ok: true,
      status: 200,
      arrayBuffer: async () => body,
      json: async () => JSON.parse(data.toString("utf-8")),
    };
  } catch {
    return { ok: false, status: 404 };
  }
};

const api = await import(
  pathToFileURL(path.join(frontendDir, "src", "lib", "staticApi.js")).href
);
await api.initialize({ bucket_id: "probe/probe", project: "probe" });

const result = {
  metrics: await api.getMetricsForRun("probe", run),
  scalarLogs: await api.getLogs("probe", run, { scalar_only: true }),
  logs: await api.getLogs("probe", run),
  configs: await api.getRunConfigs(),
};
process.stdout.write(JSON.stringify(result));
