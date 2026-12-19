import { apiFetch } from "./client";

export type MediaModelStatus = "stopped" | "starting" | "ready" | "busy" | "stopping" | "unknown";

export interface MediaModelRecord {
  model_id: string;
  kind: "image" | "video" | "voice" | "music" | "sound";
  display_name: string;
  module: string;
  shared_with: string[];
  load_policy: "shared_module" | "lazy_on_demand" | string;
  idle_unload_s: number | null;
  enabled: boolean;
  mcp_core: boolean;
  available: boolean | null;
  status: MediaModelStatus;
  loaded: boolean | null;
  held_mb: number | null;
  idle: boolean | null;
  busy_reason: string | null;
  observed_at: number;
}

export interface MediaDeploymentRecord {
  deployment_id: string;
  display_name: string;
  kind: string;
  host: string;
  port?: number | null;
  endpoint?: string | null;
  enabled: boolean;
  disabled_reason?: string | null;
  allow_media_preempt: boolean;
  state: string;
  healthy: boolean | null;
  in_flight: number | null;
  can_stop_safely: boolean;
  paused_by_service: boolean;
  pause_operation_id: string | null;
  reason?: string | null;
  direct_client_notice?: string;
}

export interface MediaRecoveryRecord {
  operation_id: string;
  target: string;
  state: string;
  elapsed_paused_s: number;
  max_pause_s: number;
  max_pause_exceeded: boolean;
  exceeded_message: string | null;
  error?: string | null;
  occupancy_snapshot?: {
    mem_available_mb: number | null;
    mem_free_mb: number | null;
    deployment_state: string;
  };
}

export interface MediaCallerBinding {
  principal: string;
  deployment_id: string;
  updated_at: number;
  note?: string;
}

export interface MediaOverviewResponse {
  available: boolean;
  reason?: string;
  studio_ok?: boolean;
  studio_error?: string | null;
  studio_version?: string | null;
  engine?: string | null;
  memory?: {
    available_mb: number | null;
    total_mb: number | null;
    floor_mb: number | null;
    headroom_mb: number | null;
    releasable_mb: number | null;
  } | null;
  active_studio_jobs?: number;
  models: MediaModelRecord[];
  deployments: MediaDeploymentRecord[];
  recoveries: MediaRecoveryRecord[];
  caller_bindings: MediaCallerBinding[];
  observed_at?: number;
}

export async function fetchMediaModels(sparkId: string): Promise<MediaOverviewResponse> {
  return apiFetch<MediaOverviewResponse>(`/api/sparks/${encodeURIComponent(sparkId)}/media-models`);
}

export async function startMediaModel(sparkId: string, modelId: string): Promise<unknown> {
  return apiFetch(`/api/sparks/${encodeURIComponent(sparkId)}/media-models/${encodeURIComponent(modelId)}/start`, {
    method: "POST",
    body: JSON.stringify({}),
  });
}

export async function stopMediaModel(sparkId: string, modelId: string): Promise<unknown> {
  return apiFetch(`/api/sparks/${encodeURIComponent(sparkId)}/media-models/${encodeURIComponent(modelId)}/stop`, {
    method: "POST",
    body: JSON.stringify({}),
  });
}

export async function recheckRestoreMedia(sparkId: string, opId: string): Promise<unknown> {
  return apiFetch(`/api/sparks/${encodeURIComponent(sparkId)}/media-recovery/${encodeURIComponent(opId)}/recheck-restore`, {
    method: "POST",
    body: JSON.stringify({}),
  });
}

export async function forceRestoreMedia(sparkId: string, opId: string): Promise<unknown> {
  return apiFetch(`/api/sparks/${encodeURIComponent(sparkId)}/media-recovery/${encodeURIComponent(opId)}/force-restore`, {
    method: "POST",
    body: JSON.stringify({ confirmed: true, ackRisk: true }),
  });
}

export async function updateDeploymentPreempt(
  sparkId: string,
  deploymentId: string,
  allowMediaPreempt: boolean,
  reason = ""
): Promise<unknown> {
  return apiFetch(`/api/sparks/${encodeURIComponent(sparkId)}/media-deployments/${encodeURIComponent(deploymentId)}/preempt`, {
    method: "PUT",
    body: JSON.stringify({ allowMediaPreempt, reason }),
  });
}

export async function updateCallerBinding(
  sparkId: string,
  principal: string,
  deploymentId: string,
  note = ""
): Promise<unknown> {
  return apiFetch(`/api/sparks/${encodeURIComponent(sparkId)}/media-caller-bindings/${encodeURIComponent(principal)}`, {
    method: "PUT",
    body: JSON.stringify({ deploymentId, note }),
  });
}
