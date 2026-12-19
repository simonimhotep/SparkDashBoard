import { act } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { OverviewPage } from "./OverviewPage";
import { _resetMediaModelsCache } from "../../hooks/mediaModelsCache";
import { flush, render } from "../../testing/render";
import type { SparkSnapshot } from "../../api/types";

const fetchMediaModels = vi.fn();
const startMediaModel = vi.fn();
vi.mock("../../api/mediaClient", () => ({
  fetchMediaModels: (...a: unknown[]) => fetchMediaModels(...a),
  startMediaModel: (...a: unknown[]) => startMediaModel(...a),
  stopMediaModel: vi.fn(),
}));

/** The RTX PRO 6000 host as the live instance reported it. */
function host(overrides: { cpuTemp?: number; kind?: "spark" | "host" } = {}): SparkSnapshot {
  return {
    id: "rtx-pro-6000",
    name: "RTX PRO 6000",
    kind: overrides.kind ?? "host",
    online: true,
    uptime: 1000,
    disabledDevices: [],
    disabledInterfaces: [],
    llmPort: 30000,
    llmPorts: [30000],
    metrics: {
      gpu: {
        usage: 37,
        temperature: 44,
        vram: { used: 90_000, total: 97_887, available: 7_887, percentage: 92 },
        power: { draw: 80, limit: 600 },
      },
      cpu: { temperature: overrides.cpuTemp ?? 0 },
      ram: { used: 40_000, total: 128_000 },
      storage: [
        { label: "/", device: "nvme1n1p2", used: 836_010, total: 1_875_626, percentage: 44.6 },
      ],
      llm: [{ available: true, backend: "sglang", modelId: "qwen38-exl3-ple8", generationTps: 0, prefillTps: 0 }],
    },
  } as unknown as SparkSnapshot;
}

/** Bar labels in render order. */
function barLabels(container: HTMLElement): string[] {
  return [
    ...container.querySelectorAll(
      ".ov-lbl > span:first-child, .space-y-1 > div:first-child > span:first-child"
    ),
  ].map(
    (el) => el.textContent ?? ""
  );
}

describe("Overview card", () => {
  it("names each bar for what it measures", () => {
    const { container } = render(<OverviewPage sparks={[host({ cpuTemp: 51 })]} />);
    expect(barLabels(container)).toEqual(["VRAM", "GPU", "RAM", "GPU temp", "GPU power", "CPU temp"]);
  });

  it("calls the temperature bar GPU temp even without a CPU sensor", () => {
    // A GB10 has no CPU package sensor; this used to read "Temperature".
    const { container } = render(<OverviewPage sparks={[host({ kind: "spark" })]} />);
    expect(barLabels(container)).toEqual(["VRAM", "GPU", "GPU temp", "GPU power"]);
  });

  it("fits a 1.8 TB root disk in the Storage mini-stat", () => {
    const { container } = render(<OverviewPage sparks={[host()]} />);
    const label = [...container.querySelectorAll("span")].find((el) => el.textContent === "Storage");
    const value = label?.nextElementSibling as HTMLElement | null;
    expect(value?.textContent).toBe("816 GB / 1.8 TB");
    expect(value?.title).toBe("816.4 GB of 1831.7 GB used (45%)");
  });

  it("calls SGLang by its name", () => {
    const { container } = render(<OverviewPage sparks={[host()]} />);
    // The engine name rides in the model row's tooltip.
    expect(container.querySelector('[title*="SGLang"]')).not.toBeNull();
    expect(container.innerHTML).not.toContain("sgLang");
  });
});

describe("Overview panels can be hidden", () => {
  const tileLabels = (c: HTMLElement) => [...c.querySelectorAll(".ov-kpi .eyebrow")].map((e) => e.textContent);

  it("shows the four tiles, the cards and Recent activity by default", () => {
    const { container } = render(<OverviewPage sparks={[host()]} />);
    expect(tileLabels(container)).toEqual(["Fleet decode", "Fleet power", "Memory in use", "Online"]);
    expect(container.querySelector('[aria-label="Recent activity"]')).not.toBeNull();
    expect(container.textContent).not.toContain("Inference activity");
  });

  it("counts hidden cluster workers in Fleet power", () => {
    const head = { ...host({ kind: "spark" }), id: "head", role: "head" } as SparkSnapshot;
    const worker = { ...host({ kind: "spark" }), id: "worker", role: "worker" } as SparkSnapshot;
    const { container } = render(<OverviewPage sparks={[head, worker]} hideWorkers />);
    const power = [...container.querySelectorAll(".ov-kpi")].find((k) => k.textContent?.includes("Fleet power"));
    expect(power?.querySelector(".big-num")?.textContent).toContain("160");
  });

  it("hides single tiles and sizes the row to the rest", () => {
    const { container } = render(<OverviewPage sparks={[host()]} kpis={{ decode: false, memory: false }} />);
    expect(tileLabels(container)).toEqual(["Fleet power", "Online"]);
    expect(container.querySelector(".ov-kpis")?.getAttribute("data-count")).toBe("2");
  });

  it("drops the whole tile row when every tile is hidden", () => {
    const { container } = render(
      <OverviewPage sparks={[host()]} kpis={{ decode: false, power: false, memory: false, tokens: false }} />
    );
    expect(container.querySelector(".ov-kpis")).toBeNull();
  });

  it("hides Recent activity, and the side column when nothing is left in it", () => {
    const { container } = render(
      <OverviewPage sparks={[host()]} showActivityFeed={false} showFleetEnergy={false} showLlmTokenTotals={false} />
    );
    expect(container.querySelector('[aria-label="Recent activity"]')).toBeNull();
    expect(container.querySelector(".ov-side")).toBeNull();
  });
});

describe("Overview Studio media module strip", () => {
  beforeEach(() => {
    _resetMediaModelsCache();
    fetchMediaModels.mockReset();
    startMediaModel.mockReset();
  });
  afterEach(() => {
    _resetMediaModelsCache();
  });

  it("switches between LLMs and Media tabs on an idle Spark card and triggers startMediaModel", async () => {
    fetchMediaModels.mockResolvedValue({
      available: true,
      studio_ok: true,
      models: [
        { model_id: "flux3k-fast", kind: "image", display_name: "FLUX3-K Fast", module: "comfy", shared_with: ["fasth3"], load_policy: "shared_module", idle_unload_s: null, enabled: true, mcp_core: true, available: true, status: "stopped", loaded: false, held_mb: 0, idle: false, busy_reason: null, observed_at: 1000 },
        { model_id: "drama-3", kind: "voice", display_name: "Fish Audio Drama 3", module: "voice", shared_with: [], load_policy: "lazy_on_demand", idle_unload_s: 300, enabled: true, mcp_core: true, available: true, status: "stopped", loaded: false, held_mb: 0, idle: false, busy_reason: null, observed_at: 1000 },
        { model_id: "yue2-3b", kind: "music", display_name: "YuE2 3B", module: "music", shared_with: [], load_policy: "lazy_on_demand", idle_unload_s: 300, enabled: true, mcp_core: false, available: true, status: "stopped", loaded: false, held_mb: 0, idle: false, busy_reason: null, observed_at: 1000 },
      ],
      deployments: [],
      recoveries: [],
      caller_bindings: [],
    });
    startMediaModel.mockResolvedValue({ ok: true });
    const base = host({ kind: "spark" });
    const spark = {
      ...base,
      id: "spark-e4ee",
      platform: "linux",
      comfyMonitoring: true,
      metrics: { ...base.metrics, llm: [], comfy: { available: false, port: 8190 } },
    } as unknown as SparkSnapshot;
    const { container } = render(<OverviewPage sparks={[spark]} onSelectSpark={vi.fn()} />);
    await flush();
    await flush();

    expect(container.textContent).toContain("Comfy · standby");
    expect(container.querySelector(".ov-launch-tabs")).not.toBeNull();
    expect(container.querySelector(".ov-launch--media")).toBeNull();

    const mediaTab = [...container.querySelectorAll('[role="tab"]')].find((b) =>
      b.textContent?.includes("Media")
    ) as HTMLButtonElement;
    act(() => mediaTab.click());

    expect(container.textContent).toContain("ComfyUI · Image / Video / SFX");
    const strip = container.querySelector(".ov-launch--media")!;
    const startBtn = [...strip.querySelectorAll("button")].find((b) => b.textContent === "Start")!;
    await act(async () => startBtn.click());
    await flush();
    expect(startMediaModel).toHaveBeenCalledWith("spark-e4ee", "flux3k-fast");
  });

  it("renders a collapsed media toggle bar when an LLM is actively serving", async () => {
    fetchMediaModels.mockResolvedValue({
      available: true,
      studio_ok: true,
      models: [
        { model_id: "flux3k-fast", kind: "image", display_name: "FLUX3-K Fast", module: "comfy", shared_with: [], load_policy: "shared_module", idle_unload_s: null, enabled: true, mcp_core: true, available: true, status: "ready", loaded: true, held_mb: 1000, idle: true, busy_reason: null, observed_at: 1000 },
      ],
      deployments: [],
      recoveries: [],
      caller_bindings: [],
    });
    const spark = {
      ...host({ kind: "spark" }),
      id: "spark-e4ee",
      platform: "linux",
      comfyMonitoring: true,
    } as unknown as SparkSnapshot;
    const { container } = render(<OverviewPage sparks={[spark]} onSelectSpark={vi.fn()} />);
    await flush();
    await flush();

    const bar = container.querySelector(".ov-media-bar")!;
    expect(bar).not.toBeNull();
    expect(bar.textContent).toContain("Media · 1 ready");
    expect(container.querySelector(".ov-launch--media")).toBeNull();

    const showBtn = [...bar.querySelectorAll("button")].find((b) => b.textContent === "Show")!;
    act(() => showBtn.click());
    expect(container.querySelector(".ov-launch--media")).not.toBeNull();
  });
});
