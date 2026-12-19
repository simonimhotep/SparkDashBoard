import { act } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { _resetMediaModelsCache } from "../../hooks/mediaModelsCache";
import { flush, render } from "../../testing/render";
import type { ComfyMetrics } from "../../api/types";

const fetchMediaModels = vi.fn();
const startMediaModel = vi.fn();
const stopMediaModel = vi.fn();

vi.mock("../../api/client", () => ({
  cancelComfyJob: vi.fn(),
}));
vi.mock("../../api/mediaClient", () => ({
  fetchMediaModels: (...a: unknown[]) => fetchMediaModels(...a),
  startMediaModel: (...a: unknown[]) => startMediaModel(...a),
  stopMediaModel: (...a: unknown[]) => stopMediaModel(...a),
}));

import { ComfyPanel } from "./ComfyPanel";

const studioMedia = (status: "stopped" | "ready") => ({
  available: true,
  studio_ok: true,
  models: [
    {
      model_id: "flux3k-fast",
      kind: "image",
      display_name: "FLUX3-K Fast",
      module: "comfy",
      shared_with: ["fasth3", "sfx-foley"],
      load_policy: "shared_module",
      idle_unload_s: null,
      enabled: true,
      mcp_core: true,
      available: true,
      status,
      loaded: status === "ready",
      held_mb: 0,
      idle: true,
      busy_reason: null,
      observed_at: 1000,
    },
  ],
  deployments: [],
  recoveries: [],
  caller_bindings: [],
});

describe("ComfyPanel Studio :8190 integration", () => {
  beforeEach(() => {
    _resetMediaModelsCache();
    fetchMediaModels.mockReset();
    startMediaModel.mockReset();
    stopMediaModel.mockReset();
  });
  afterEach(() => {
    _resetMediaModelsCache();
  });

  it("shows standby state and Start ComfyUI button instead of Not reachable when Studio manages comfy", async () => {
    fetchMediaModels.mockResolvedValue(studioMedia("stopped"));
    startMediaModel.mockResolvedValue({ ok: true });
    const { container } = render(
      <ComfyPanel comfy={{ available: false, port: 8190, error: "fetch failed" } as ComfyMetrics} comfyPort={8190} sparkId="spark-e4ee" />
    );
    await flush();
    await flush();
    expect(container.textContent).toContain("Standby");
    expect(container.textContent).not.toContain("Not reachable");
    const btn = [...container.querySelectorAll("button")].find((b) => b.textContent === "Start ComfyUI")!;
    await act(async () => btn.click());
    await flush();
    expect(startMediaModel).toHaveBeenCalledWith("spark-e4ee", "flux3k-fast");
  });

  it("shows Stop with shared-module confirmation when online under Studio", async () => {
    fetchMediaModels.mockResolvedValue(studioMedia("ready"));
    stopMediaModel.mockResolvedValue({ ok: true });
    const { container } = render(
      <ComfyPanel
        comfy={{ available: true, port: 8190, version: "0.3.0", deviceType: "cuda", queueRunning: 0, queuePending: 0, pendingJobs: [], error: null } as unknown as ComfyMetrics}
        comfyPort={8190}
        sparkId="spark-e4ee"
      />
    );
    await flush();
    await flush();
    const stopBtn = [...container.querySelectorAll("button")].find((b) => b.textContent === "Stop")!;
    act(() => stopBtn.click());
    expect(stopMediaModel).not.toHaveBeenCalled();
    expect(container.textContent).toContain("FLUX3-K Fast, fasth3, sfx-foley");
    const confirmBtn = [...container.querySelectorAll("button")].find((b) => b.textContent === "Stop Shared Module")!;
    await act(async () => confirmBtn.click());
    await flush();
    expect(stopMediaModel).toHaveBeenCalledWith("spark-e4ee", "flux3k-fast");
  });
});
