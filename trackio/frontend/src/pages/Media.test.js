import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mount, tick, unmount } from "svelte";
import Media from "./Media.svelte";
import { getLogs } from "../lib/api.js";

vi.mock("../lib/api.js", () => ({
  getLogs: vi.fn(),
  getMediaUrl: (path) => `/file?path=${path}`,
}));

const LONG_RUN = "wav2vec2-large-conformer-lr3e-4-bs64-warmup8k-specaugment-seed1234";

let component;
let target;

const image = (step) => ({
  step,
  "images/spectrogram": { _type: "trackio.image", file_path: `img-${step}.png` },
});

async function render(logs) {
  getLogs.mockResolvedValue(logs);
  const run = { id: "run-1", name: LONG_RUN };
  component = mount(Media, {
    target,
    props: { project: "demo", selectedRuns: [run], allRuns: [run] },
  });
  await vi.waitFor(() =>
    expect(target.querySelectorAll(".media-meta").length).toBeGreaterThan(0),
  );
}

const footers = () =>
  [...target.querySelectorAll(".media-meta")].map((meta) =>
    [...meta.children]
      .filter((child) => !child.classList.contains("run-dot"))
      .map((child) => child.textContent),
  );

beforeEach(() => {
  vi.resetAllMocks();
  target = document.createElement("div");
  document.body.appendChild(target);
});

afterEach(async () => {
  if (component) await unmount(component);
  component = null;
  target.remove();
});

describe("media card footer", () => {
  it("puts the step in its own element before the run name, including step 0", async () => {
    await render([image(0), image(500), image(1500)]);

    expect(footers()).toEqual([
      ["Step 1500", "·", LONG_RUN],
      ["Step 500", "·", LONG_RUN],
      ["Step 0", "·", LONG_RUN],
    ]);
    const meta = target.querySelector(".media-meta");
    expect(meta.title).toBe(`Step 1500 · ${LONG_RUN}`);
    expect(meta.querySelector(".meta-step").textContent).toBe("Step 1500");
    expect(meta.querySelector(".meta-text").textContent).toBe(LONG_RUN);
  });

  it("uses the same footer for 3D object cards", async () => {
    await render([
      {
        step: 40,
        "scene/mesh": {
          _type: "trackio.object3d",
          file_path: "mesh.glb",
          format: "glb",
          kind: "mesh",
        },
      },
    ]);

    expect(footers()).toEqual([["Step 40", "·", LONG_RUN]]);
  });

  it("keeps the image counter after the run name in the preview", async () => {
    await render([image(0), image(500)]);

    target.querySelector('button[aria-label^="Open"]').click();
    await tick();

    const modalFooter = footers().at(-1);
    expect(modalFooter).toEqual(["Step 500", "·", LONG_RUN, "1 / 2"]);
  });
});
