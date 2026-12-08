import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { mount, unmount } from "svelte";
import MediaMeta from "./MediaMeta.svelte";

let component;
let target;

function render(props) {
  component = mount(MediaMeta, { target, props });
  return target.querySelector(".media-meta");
}

beforeEach(() => {
  target = document.createElement("div");
  document.body.appendChild(target);
});

afterEach(async () => {
  if (component) await unmount(component);
  component = null;
  target.remove();
});

describe("MediaMeta", () => {
  it("renders no step and no separator when the step is missing", () => {
    const meta = render({ run: "baseline", step: null });

    expect(meta.querySelector(".meta-step")).toBeNull();
    expect(meta.querySelector(".meta-sep")).toBeNull();
    expect(meta.querySelector(".meta-text").textContent).toBe("baseline");
    expect(meta.title).toBe("baseline");
  });

  it("groups the run dot with the step so they wrap together ahead of the run name", () => {
    const meta = render({ run: "baseline", step: 2000 });

    const [lead, separator, text] = meta.children;
    expect([...lead.children].map((child) => child.className.split(" ")[0])).toEqual([
      "run-dot",
      "meta-step",
    ]);
    expect(separator.className).toContain("meta-sep");
    expect(text.textContent).toBe("baseline");
  });

  it("renders no dangling separator when the run name is empty", () => {
    const meta = render({ run: "", step: 3 });

    expect(meta.querySelector(".meta-step").textContent).toBe("Step 3");
    expect(meta.querySelector(".meta-sep")).toBeNull();
    expect(meta.querySelector(".meta-text")).toBeNull();
    expect(meta.title).toBe("Step 3");
  });
});
