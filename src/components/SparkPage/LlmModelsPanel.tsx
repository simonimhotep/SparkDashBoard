import { useTranslation } from "react-i18next";
import type { TFunction } from "i18next";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  DndContext,
  KeyboardSensor,
  PointerSensor,
  closestCenter,
  useSensor,
  useSensors,
  type DragEndEvent,
} from "@dnd-kit/core";
import {
  SortableContext,
  arrayMove,
  sortableKeyboardCoordinates,
  useSortable,
  verticalListSortingStrategy,
} from "@dnd-kit/sortable";
import { CSS } from "@dnd-kit/utilities";
import type { LauncherAction, LauncherJob, LauncherRunState, LlmLauncher, SparkSnapshot } from "../../api/types";
import { removeLauncher, reorderLaunchers, runLauncher } from "../../api/client";
import {
  forceRestoreMedia,
  recheckRestoreMedia,
  startMediaModel,
  stopMediaModel,
  updateCallerBinding,
  updateDeploymentPreempt,
  type MediaModelRecord,
  type MediaRecoveryRecord,
} from "../../api/mediaClient";
import { fetchLaunchersCached, invalidateLaunchers, patchCachedStatus } from "../../hooks/launcherCache";
import { invalidateMediaModels, useMediaModels } from "../../hooks/mediaModelsCache";
import { useLauncherJob } from "../../hooks/useLauncherJob";
import { LiveTerminal, terminalText } from "../ui/LiveTerminal";
import { Panel } from "../ui/Panel";
import { Tag, type TagTone } from "../ui/Tag";
import { BotIcon, EditIcon, ExpandIcon, GripVerticalIcon, PlusIcon, XIcon } from "../ui/icons";
import { useModelOutputPreference, TerminalModal } from "../ui/ModelOutput";
import { RuntimeLauncher } from "./RuntimeLauncher";
import { LlmLauncherDialog } from "./LlmLauncherDialog";

const STATUS_REFRESH_MS = 20_000;
const MEDIA_GROUP_ORDER: Array<MediaModelRecord["kind"]> = ["image", "video", "voice", "music", "sound"];

const MCP_SNIPPET_DSH = `- insert:
    - id: spark-media
      name: "@deepseek-ai/dsh-mcp-client"
      config:
        serverName: spark-media
        transport: stdio
        command: ssh
        args:
          - -o
          - BatchMode=yes
          - <ssh-host>
          - "MEDIA_MANAGER_PRINCIPAL=dsh MEDIA_MANAGER_TOKEN_FILE=~/.config/spark-media-manager/agent-dsh.token PYTHONPATH=~/.local/share/spark-media-manager /usr/bin/python3 -m spark_media_manager mcp"
        toolCallTimeoutMs: 900000`;

const MCP_SNIPPET_CLAUDE = `{
  "mcpServers": {
    "spark-media": {
      "type": "stdio",
      "command": "ssh",
      "args": [
        "-o",
        "BatchMode=yes",
        "<ssh-host>",
        "MEDIA_MANAGER_PRINCIPAL=claude-code MEDIA_MANAGER_TOKEN_FILE=~/.config/spark-media-manager/agent-claude.token PYTHONPATH=~/.local/share/spark-media-manager /usr/bin/python3 -m spark_media_manager mcp"
      ]
    }
  }
}`;

function mediaStatusTone(status: MediaModelRecord["status"]): TagTone {
  if (status === "ready") return "good";
  if (status === "busy" || status === "starting" || status === "stopping") return "info";
  if (status === "unknown") return "bad";
  return "neutral";
}

function fmtMediaMb(val: number | null | undefined): string {
  if (val == null || !Number.isFinite(val)) return "—";
  if (val >= 1024) return `${(val / 1024).toFixed(1)} GiB`;
  return `${Math.round(val)} MiB`;
}

export function formatElapsed(ms: number): string {
  const s = Math.max(0, Math.floor(ms / 1000));
  const m = Math.floor(s / 60);
  const h = Math.floor(m / 60);
  if (h > 0) return `${h}h ${String(m % 60).padStart(2, "0")}m`;
  if (m > 0) return `${m}m ${String(s % 60).padStart(2, "0")}s`;
  return `${s}s`;
}

export function jobHeadline(job: LauncherJob, t: TFunction): string {
  // A start job follows a script that may keep running for days, so it is not "starting" forever.
  if (job.status === "running") {
    if (job.action === "stop") return t("models.stoppingName", { name: job.launcherName });
    return job.action === "start" ? t("models.startingName", { name: job.launcherName }) : t("models.outputName", { name: job.launcherName });
  }
  if (job.action === "attach") return t("models.outputName", { name: job.launcherName });
  const noun = job.action === "start" ? t("models.startScript") : t("models.stopScript");
  if (job.status === "completed") return t("models.finishedName", { name: job.launcherName, script: noun });
  if (job.status === "cancelled") return t("models.cancelledName", { name: job.launcherName });
  if (job.status === "detached") return t("models.detachedName", { name: job.launcherName });
  return t("models.failedName", { name: job.launcherName, script: noun, exit: job.exitCode != null ? t("models.exit", { code: job.exitCode }) : "" });
}

export function jobTone(job: LauncherJob): TagTone {
  if (job.status === "running") return "info";
  if (job.status === "completed") return "good";
  if (job.status === "failed") return "bad";
  return "neutral";
}

function statusLabels(t: TFunction): Record<LauncherJob["status"], string> { return {
  running: t("models.running"),
  completed: t("models.finished"),
  failed: t("models.failed"),
  cancelled: t("models.stoppedWatching"),
  detached: t("models.stoppedWatching"),
}; }

function Elapsed({ job }: { job: LauncherJob }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (job.status !== "running") return;
    const t = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(t);
  }, [job.status]);
  const end = job.finishedAt ?? now;
  return <span className="mono">{formatElapsed(end - job.startedAt)}</span>;
}


/** One model row. The grip is the drag handle (keyboard: Space, arrow keys, Space); it is hidden when there is nothing to reorder. */
function SortableLaunch({
  id,
  name,
  state,
  reorderable,
  t,
  children,
}: {
  id: string;
  name: string;
  state: LauncherRunState;
  reorderable: boolean;
  t: TFunction;
  children: ReactNode;
}) {
  const { attributes, listeners, setNodeRef, setActivatorNodeRef, transform, transition, isDragging } = useSortable({ id });
  return (
    <li
      ref={setNodeRef}
      // dnd-kit positions the row with an inline transform; rows only travel vertically.
      style={{ transform: CSS.Transform.toString(transform ? { ...transform, x: 0 } : null), transition }}
      className={`sp-launch${reorderable ? " is-reorderable" : ""}${isDragging ? " is-dragging" : ""}`}
      data-state={state}
    >
      {children}
      {reorderable ? (
        <button
          type="button"
          ref={setActivatorNodeRef}
          {...attributes}
          {...listeners}
          className="sp-launch__grip"
          title={t("models.reorderHelp")}
          aria-label={t("models.reorderName", { name })}
        >
          <GripVerticalIcon />
        </button>
      ) : null}
    </li>
  );
}

type Confirm =
  | { kind: "stop"; id: string }
  | { kind: "remove"; id: string }
  | { kind: "switch"; id: string; otherId: string };

/**
 * Agent Macs use the authenticated profile catalog. Other hosts use registered
 * start/stop scripts and their SSH output watcher.
 */
export function LlmModelsPanel(props: { spark: SparkSnapshot; className?: string }) {
  // Keyed by Spark: the page is reused when switching Sparks, and none of this state belongs to the next one.
  if (props.spark.kind === "mac" && props.spark.macTransport === "agent") {
    return <RuntimeLauncher key={props.spark.id} sparkId={props.spark.id}
      metricsRuntimes={props.spark.metrics.runtimes} agentOnline={props.spark.metrics.agentOnline}
      className={props.className} />;
  }
  return <LlmModelsPanelFor key={props.spark.id} {...props} />;
}

function LlmModelsPanelFor({ spark, className }: { spark: SparkSnapshot; className?: string }) {
  const { t } = useTranslation("hardware");
  const sparkId = spark.id;
  const [launchers, setLaunchers] = useState<LlmLauncher[]>([]);
  const [statuses, setStatuses] = useState<Record<string, LauncherRunState>>({});
  const [loaded, setLoaded] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [stopFailed, setStopFailed] = useState(false);
  const [dialog, setDialog] = useState<{ open: boolean; launcher: LlmLauncher | null }>({ open: false, launcher: null });
  const [confirm, setConfirm] = useState<Confirm | null>(null);
  const [termOpen, setTermOpen] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [autoShow, toggleAutoShow] = useModelOutputPreference();
  const [queuedStart, setQueuedStart] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const mediaEnabled = spark.kind === "spark" && spark.platform !== "windows";
  const { data: media, refresh: refreshMedia } = useMediaModels(sparkId, mediaEnabled);
  const [mediaBusyKey, setMediaBusyKey] = useState<string | null>(null);
  const [mediaError, setMediaError] = useState<string | null>(null);
  const [mediaConfirmStop, setMediaConfirmStop] = useState<string | null>(null);
  const [forceTarget, setForceTarget] = useState<MediaRecoveryRecord | null>(null);
  const [forceAck, setForceAck] = useState(false);
  const [showPreempt, setShowPreempt] = useState(false);
  const [showGuide, setShowGuide] = useState(false);
  const [bindPrincipal, setBindPrincipal] = useState("dsh");
  const [bindDeployment, setBindDeployment] = useState("");
  const [copiedMcp, setCopiedMcp] = useState<"dsh" | "claude" | null>(null);
  const [activeTab, setActiveTab] = useState<"llm" | "media">("llm");
  const { job, lines, partial, truncated, error: jobError, follow, cancel } = useLauncherJob(sparkId);
  const adoptedRef = useRef(false);
  // Saves of a new order still in flight: a refresh that lands meanwhile must not put the old order back.
  const savingOrderRef = useRef(0);
  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 5 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates })
  );

  // Only a stop script is exclusive. A start job is a watcher; a new action simply detaches it.
  const busy = job?.status === "running" && job.action === "stop";
  const online = spark.online;

  const refresh = useCallback(
    async (force = false) => {
      try {
        // Shared with the Overview cards: at most one SSH-backed request per Spark per few seconds.
        const res = await fetchLaunchersCached(sparkId, { force });
        if (!savingOrderRef.current) setLaunchers(res.launchers);
        if (res.statuses) setStatuses(res.statuses);
        setLoadError(null);
        setLoaded(true);
        return res;
      } catch (e) {
        setLoadError(e instanceof Error ? e.message : String(e));
        setLoaded(true);
        return null;
      }
    },
    [sparkId]
  );

  // First load: also adopt a job the server is still running (e.g. after a page reload).
  useEffect(() => {
    adoptedRef.current = false;
    void refresh(true).then((res) => {
      if (res?.job && !adoptedRef.current) {
        adoptedRef.current = true;
        follow(res.job);
        if (res.job.status === "running") setTermOpen(true);
      }
    });
  }, [sparkId, refresh, follow]);

  // Keep running/stopped fresh while the page is open.
  useEffect(() => {
    if (!online) return;
    const t = window.setInterval(() => {
      if (!document.hidden) void refresh();
    }, STATUS_REFRESH_MS);
    return () => window.clearInterval(t);
  }, [online, refresh]);

  // A finished job changes what is running: re-check, and run a queued start after its stop.
  const lastStatusRef = useRef<string | null>(null);
  useEffect(() => {
    const key = job ? `${job.id}:${job.status}` : null;
    if (key === lastStatusRef.current) return;
    lastStatusRef.current = key;
    if (!job || job.status === "running") return;
    void refresh(true);
    if (queuedStart && job.action === "stop") {
      const next = queuedStart;
      setQueuedStart(null);
      if (job.status === "completed") void run(next, "start");
      else setStopFailed(true);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [job, queuedStart, refresh]);

  async function run(launcherId: string, action: LauncherAction) {
    setActionError(null);
    setStopFailed(false);
    setConfirm(null);
    try {
      const res = await runLauncher(sparkId, launcherId, action);
      follow(res.job);
      if (action === "start" || action === "attach") {
        patchCachedStatus(sparkId, launcherId, "running");
        setStatuses((s) => ({ ...s, [launcherId]: "running" }));
      }
      if (action === "attach" || autoShow) setTermOpen(true);
    } catch (e) {
      setQueuedStart(null);
      setActionError(e instanceof Error ? e.message : String(e));
    }
  }

  function requestStart(l: LlmLauncher) {
    const other = launchers.find((x) => x.id !== l.id && statuses[x.id] === "running");
    if (other) setConfirm({ kind: "switch", id: l.id, otherId: other.id });
    else void run(l.id, "start");
  }

  async function switchTo(l: LlmLauncher, otherId: string) {
    setQueuedStart(l.id);
    await run(otherId, "stop");
  }

  async function doRemove(id: string) {
    setConfirm(null);
    try {
      await removeLauncher(sparkId, id);
      invalidateLaunchers(sparkId);
      setLaunchers((ls) => ls.filter((x) => x.id !== id));
    } catch (e) {
      setActionError(e instanceof Error ? e.message : String(e));
    }
  }

  /** Show the new order at once, save it, then take the server's list; a failed save puts the old order back. */
  function onDragEnd({ active, over }: DragEndEvent) {
    const from = launchers.findIndex((l) => l.id === active.id);
    const to = over ? launchers.findIndex((l) => l.id === over.id) : -1;
    if (from < 0 || to < 0 || from === to) return;
    const previous = launchers;
    const next = arrayMove(launchers, from, to);
    setActionError(null);
    setLaunchers(next);
    savingOrderRef.current += 1;
    reorderLaunchers(
      sparkId,
      next.map((l) => l.id)
    )
      .then((res) => {
        invalidateLaunchers(sparkId);
        setLaunchers(res.launchers);
      })
      .catch((e) => {
        setLaunchers(previous);
        setActionError(e instanceof Error ? e.message : t("models.reorderError"));
      })
      .finally(() => {
        savingOrderRef.current -= 1;
      });
  }

  async function copyOutput() {
    try {
      await navigator.clipboard.writeText(terminalText(lines, partial));
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      /* clipboard blocked: the text is still selectable */
    }
  }

  const byId = useMemo(() => new Map(launchers.map((l) => [l.id, l])), [launchers]);
  const showTerminal = Boolean(job) && termOpen;

  useEffect(() => {
    if (!bindDeployment && media?.deployments?.length) {
      setBindDeployment(media.deployments[0].deployment_id);
    }
  }, [bindDeployment, media?.deployments]);

  const mediaAvailable = Boolean(media?.available && (media.models?.length ?? 0) > 0);
  const sortedMediaModels = useMemo(() => {
    if (!media?.available) return [];
    const rank = (kind: MediaModelRecord["kind"]) => MEDIA_GROUP_ORDER.indexOf(kind);
    return [...(media.models ?? [])].sort((a, b) => rank(a.kind) - rank(b.kind));
  }, [media]);
  const openRecoveries = (media?.recoveries ?? []).filter((r) =>
    ["release_unconfirmed", "restore_failed", "paused", "unknown"].includes(r.state)
  );

  const runMediaAction = useCallback(
    async (key: string, fn: () => Promise<unknown>) => {
      setMediaBusyKey(key);
      setMediaError(null);
      try {
        await fn();
        invalidateMediaModels(sparkId);
        await refreshMedia(true);
      } catch (err) {
        setMediaError(err instanceof Error ? err.message : String(err));
      } finally {
        setMediaBusyKey(null);
      }
    },
    [sparkId, refreshMedia]
  );

  const copyMcp = async (which: "dsh" | "claude", text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedMcp(which);
      window.setTimeout(() => setCopiedMcp(null), 1500);
    } catch {
      /* clipboard blocked */
    }
  };

  const mediaStatusLabel = (s: MediaModelRecord["status"]) => {
    if (s === "ready") return t("media.status.ready");
    if (s === "busy") return t("media.status.busy");
    if (s === "starting") return t("media.status.starting");
    if (s === "stopping") return t("media.status.stopping");
    if (s === "unknown") return t("media.status.unknown");
    return t("media.status.stopped");
  };

  const mediaGroupLabel = (kind: MediaModelRecord["kind"]) => {
    if (kind === "image") return t("media.group.image");
    if (kind === "video") return t("media.group.video");
    if (kind === "voice") return t("media.group.voice");
    if (kind === "music") return t("media.group.music");
    return t("media.group.sound");
  };

  const mediaRows = sortedMediaModels.map((m) => {
    const busyRow = mediaBusyKey !== null || m.status === "busy" || m.status === "unknown";
    const isLazy = m.load_policy === "lazy_on_demand";
    const startLabel = isLazy ? t("media.warmupNoteBtn") : t("media.start");
    const stopLabel = isLazy ? t("media.releaseIdle") : t("media.stop");
    const confirmingStop = mediaConfirmStop === m.model_id;
    const isReady = m.status === "ready";
    const isStopped = m.status === "stopped";
    const locationText = m.module === "comfy" ? "comfy :8190" : `studio :7870 · ${m.module}`;
    const policyText = isLazy
      ? t("media.policyLazy", { seconds: m.idle_unload_s ?? 300 })
      : t("media.policyShared");
    return (
      <li key={m.model_id} className="sp-launch sp-launch--media" data-state={m.status}>
        <div className="sp-launch__main">
          <div className="sp-launch__title">
            <b>{m.display_name}</b>
            <Tag tone={mediaStatusTone(m.status)}>{mediaStatusLabel(m.status)}</Tag>
            <Tag tone="neutral">{mediaGroupLabel(m.kind)}</Tag>
          </div>
          <div className="sp-launch__dir mono">{locationText}</div>
          <div className="sp-launch__notes">
            {policyText}
            {m.shared_with.length > 0 ? ` · ${t("media.sharedWith", { models: m.shared_with.join(", ") })}` : ""}
            {m.busy_reason ? ` · ${m.busy_reason}` : ""}
          </div>
        </div>
        <div className="sp-launch__actions">
          {confirmingStop ? (
            <>
              <span className="sp-launch__ask">
                {t("media.confirmStopShort", { module: m.module, shared: m.shared_with.join(", ") })}
              </span>
              <button
                type="button"
                className="btn btn--sm btn--danger"
                disabled={mediaBusyKey !== null}
                onClick={() => {
                  setMediaConfirmStop(null);
                  void runMediaAction(`stop:${m.model_id}`, () => stopMediaModel(sparkId, m.model_id));
                }}
              >
                {t("media.confirmStopAction")}
              </button>
              <button type="button" className="btn btn--sm btn--ghost" onClick={() => setMediaConfirmStop(null)}>
                {t("media.cancel")}
              </button>
            </>
          ) : (
            <>
              <button
                type="button"
                className={isReady ? "btn btn--sm btn--danger" : "btn btn--sm"}
                disabled={busyRow || isStopped}
                onClick={() => {
                  if (m.shared_with.length > 0) setMediaConfirmStop(m.model_id);
                  else void runMediaAction(`stop:${m.model_id}`, () => stopMediaModel(sparkId, m.model_id));
                }}
              >
                {stopLabel}
              </button>
              <button
                type="button"
                className={isStopped ? "btn btn--sm btn--primary" : "btn btn--sm"}
                disabled={busyRow || isReady}
                onClick={() =>
                  void runMediaAction(`start:${m.model_id}`, () => startMediaModel(sparkId, m.model_id))
                }
              >
                {mediaBusyKey === `start:${m.model_id}` ? t("media.status.starting") : startLabel}
              </button>
            </>
          )}
        </div>
      </li>
    );
  });

  const rows = launchers.map((l) => {
    const state = statuses[l.id] ?? "unknown";
    const portIdx = l.port != null ? (spark.llmPorts ?? []).indexOf(l.port) : -1;
    const live = portIdx >= 0 ? spark.metrics.llm?.[portIdx] : null;
    const serving = Boolean(live?.available);
    const mine = job?.launcherId === l.id;
    const pending = confirm?.id === l.id ? confirm : null;
    const other = pending?.kind === "switch" ? byId.get(pending.otherId) : null;
    return (
      <SortableLaunch key={l.id} id={l.id} name={l.name} state={state} reorderable={launchers.length > 1} t={t}>
        <div className="sp-launch__main">
          <div className="sp-launch__title">
            <b>{l.name}</b>
            {mine && job?.status === "running" && job.action === "stop" ? (
              <Tag tone="info">{t("models.stopping")}</Tag>
            ) : serving ? (
              <Tag tone="good" title={live?.modelId ?? undefined}>
                {t("models.serving", { port: l.port })}
              </Tag>
            ) : state === "running" ? (
              <Tag tone="info" title={t("models.scriptRunning")}>
                {t("models.running")}
              </Tag>
            ) : state === "stopped" ? (
              <Tag>{t("models.stopped")}</Tag>
            ) : null}
          </div>
          <div className="sp-launch__dir mono" title={`${l.dir}/${l.startScript} · ${l.dir}/${l.stopScript}`}>
            {l.dir}
          </div>
          {l.notes ? <div className="sp-launch__notes">{l.notes}</div> : null}
          {serving && live?.modelId ? <div className="sp-launch__notes mono">{live.modelId}</div> : null}
        </div>
        <div className="sp-launch__actions">
          {pending?.kind === "stop" ? (
            <>
              <span className="sp-launch__ask">{t("models.runAsk", { script: l.stopScript })}</span>
              <button type="button" className="btn btn--sm btn--danger" onClick={() => void run(l.id, "stop")}>
                {t("models.stop")}
              </button>
              <button type="button" className="btn btn--sm btn--ghost" onClick={() => setConfirm(null)}>
                {t("models.cancel")}
              </button>
            </>
          ) : pending?.kind === "switch" ? (
            <>
              <span className="sp-launch__ask">{t("models.switchAsk", { name: other?.name ?? t("models.another") })}</span>
              <button type="button" className="btn btn--sm btn--primary" onClick={() => void switchTo(l, pending.otherId)}>
                {t("models.stopThenStart")}
              </button>
              <button
                type="button"
                className="btn btn--sm"
                title={t("models.runBothHelp")}
                onClick={() => void run(l.id, "start")}
              >
                {t("models.runBoth")}
              </button>
              <button type="button" className="btn btn--sm btn--ghost" onClick={() => setConfirm(null)}>
                {t("models.cancel")}
              </button>
            </>
          ) : pending?.kind === "remove" ? (
            <>
              <span className="sp-launch__ask">{t("models.removeAsk")}</span>
              <button type="button" className="btn btn--sm btn--danger" onClick={() => void doRemove(l.id)}>
                {t("models.remove")}
              </button>
              <button type="button" className="btn btn--sm btn--ghost" onClick={() => setConfirm(null)}>
                {t("models.cancel")}
              </button>
            </>
          ) : (
            <>
              {state === "running" ? (
                <>
                  <button
                    type="button"
                    className="btn btn--sm"
                    disabled={busy}
                    onClick={() => void run(l.id, "attach")}
                    title={t("models.showHelp")}
                  >
                    {t("models.output")}
                  </button>
                  <button
                    type="button"
                    className="btn btn--sm btn--danger"
                    disabled={busy || !online}
                    onClick={() => setConfirm({ kind: "stop", id: l.id })}
                  >
                    {t("models.stop")}
                  </button>
                </>
              ) : (
                <>
                  <button
                    type="button"
                    className="btn btn--sm"
                    disabled={busy || !online}
                    onClick={() => setConfirm({ kind: "stop", id: l.id })}
                    title={t("models.stopHelp", { script: l.stopScript })}
                  >
                    {t("models.stop")}
                  </button>
                  <button
                    type="button"
                    className="btn btn--sm btn--primary"
                    disabled={busy || !online}
                    onClick={() => requestStart(l)}
                  >
                    {t("models.start")}
                  </button>
                </>
              )}
              <button
                type="button"
                className="sp-iconbtn"
                aria-label={t("models.editName", { name: l.name })}
                title={t("models.edit")}
                disabled={busy && mine}
                onClick={() => setDialog({ open: true, launcher: l })}
              >
                <EditIcon className="h-3.5 w-3.5" />
              </button>
              <button
                type="button"
                className="sp-iconbtn"
                aria-label={t("models.removeName", { name: l.name })}
                title={t("models.removeTitle")}
                disabled={busy && mine}
                onClick={() => setConfirm({ kind: "remove", id: l.id })}
              >
                <XIcon className="h-3.5 w-3.5" />
              </button>
            </>
          )}
        </div>
      </SortableLaunch>
    );
  });

  const mediaActiveCount = sortedMediaModels.filter(
    (m) => m.status === "ready" || m.status === "busy" || m.status === "starting"
  ).length;
  const llmActiveCount = launchers.filter((l) => {
    const portIdx = l.port != null ? (spark.llmPorts ?? []).indexOf(l.port) : -1;
    const live = portIdx >= 0 ? spark.metrics.llm?.[portIdx] : null;
    return statuses[l.id] === "running" || Boolean(live?.available);
  }).length;
  const showMediaTab = mediaAvailable && activeTab === "media";

  return (
    <Panel
      title={t("models.models")}
      icon={<BotIcon className="h-4 w-4" />}
      className={className}
      actions={
        <div className="sp-models__head-actions">
          {showMediaTab ? (
            <>
              <button
                type="button"
                className={showPreempt ? "btn btn--sm" : "btn btn--sm btn--ghost"}
                onClick={() => setShowPreempt((v) => !v)}
              >
                {t("media.preemptToggle")}
              </button>
              <button
                type="button"
                className={showGuide ? "btn btn--sm" : "btn btn--sm btn--ghost"}
                onClick={() => setShowGuide((v) => !v)}
              >
                {t("media.guideToggle")}
              </button>
            </>
          ) : (
            <button type="button" className="btn btn--sm" onClick={() => setDialog({ open: true, launcher: null })}>
              <PlusIcon className="h-3.5 w-3.5" />
              {t("models.add")}
            </button>
          )}
        </div>
      }
    >
      <div className="sp-models">
        {mediaAvailable && openRecoveries.length > 0 ? (
          <div className="sp-models__drawer sp-models__drawer--warn" role="region" aria-label={t("media.recoveryHeading")}>
            {openRecoveries.map((rec) => (
              <div key={rec.operation_id} className="sp-models__recovery">
                <div className="sp-models__subhead">
                  <strong>{t("media.recoveryTitle", { target: rec.target, state: rec.state })}</strong>
                  <Tag tone="bad">{rec.state}</Tag>
                </div>
                {rec.max_pause_exceeded && rec.state === "release_unconfirmed" ? (
                  <p className="sp-models__error">{t("media.maxPauseExceeded")}</p>
                ) : null}
                <p className="sp-models__hint">
                  {t("media.occupancyLine", {
                    available: fmtMediaMb(rec.occupancy_snapshot?.mem_available_mb),
                    free: fmtMediaMb(rec.occupancy_snapshot?.mem_free_mb),
                    state: rec.occupancy_snapshot?.deployment_state ?? "unknown",
                  })}
                </p>
                {rec.error ? <p className="sp-models__hint">{rec.error}</p> : null}
                <div className="sp-launch__actions">
                  <button
                    type="button"
                    className="btn btn--sm btn--primary"
                    disabled={mediaBusyKey !== null}
                    onClick={() =>
                      void runMediaAction(`recheck:${rec.operation_id}`, () =>
                        recheckRestoreMedia(sparkId, rec.operation_id)
                      )
                    }
                  >
                    {t("media.recheckAndRestore")}
                  </button>
                  <button
                    type="button"
                    className="btn btn--sm btn--danger"
                    disabled={mediaBusyKey !== null}
                    onClick={() => {
                      setForceTarget(rec);
                      setForceAck(false);
                    }}
                  >
                    {t("media.forceRestore")}
                  </button>
                </div>
              </div>
            ))}
          </div>
        ) : null}
        {forceTarget ? (
          <div className="sp-models__drawer sp-models__drawer--danger" role="alertdialog" aria-label={t("media.forceTitle")}>
            <p className="sp-models__error">{t("media.forceWarning", { target: forceTarget.target })}</p>
            <p className="sp-models__hint">
              {t("media.occupancyLine", {
                available: fmtMediaMb(forceTarget.occupancy_snapshot?.mem_available_mb),
                free: fmtMediaMb(forceTarget.occupancy_snapshot?.mem_free_mb),
                state: forceTarget.occupancy_snapshot?.deployment_state ?? "unknown",
              })}
            </p>
            <label className="sp-models__pref">
              <input type="checkbox" checked={forceAck} onChange={(e) => setForceAck(e.target.checked)} />
              <span>{t("media.forceAckLabel")}</span>
            </label>
            <div className="sp-launch__actions">
              <button
                type="button"
                className="btn btn--sm btn--danger"
                disabled={!forceAck || mediaBusyKey !== null}
                onClick={() => {
                  const target = forceTarget;
                  setForceTarget(null);
                  setForceAck(false);
                  void runMediaAction(`force:${target.operation_id}`, () =>
                    forceRestoreMedia(sparkId, target.operation_id)
                  );
                }}
              >
                {t("media.forceConfirmAction")}
              </button>
              <button type="button" className="btn btn--sm btn--ghost" onClick={() => setForceTarget(null)}>
                {t("media.cancel")}
              </button>
            </div>
          </div>
        ) : null}
        {mediaAvailable ? (
          <div className="sp-models__tabs">
            <div className="seg" role="tablist" aria-label={t("models.tabsAria")}>
              <button
                type="button"
                role="tab"
                aria-selected={!showMediaTab}
                className={!showMediaTab ? "is-on" : ""}
                onClick={() => setActiveTab("llm")}
              >
                {t("models.tabLlm", { count: launchers.length })}
                {llmActiveCount > 0 ? <i className="sp-tab-dot" aria-hidden /> : null}
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={showMediaTab}
                className={showMediaTab ? "is-on" : ""}
                onClick={() => setActiveTab("media")}
              >
                {mediaActiveCount > 0
                  ? t("models.tabMediaActive", { count: sortedMediaModels.length, active: mediaActiveCount })
                  : t("models.tabMedia", { count: sortedMediaModels.length })}
                {mediaActiveCount > 0 ? <i className="sp-tab-dot" aria-hidden /> : null}
              </button>
            </div>
          </div>
        ) : null}
        {!showMediaTab ? (
          <>
        {loadError ? (
          <p className="sp-models__error" role="alert">
            {t("models.loadFailed", { error: loadError })}
          </p>
        ) : null}
        {loaded && !loadError && launchers.length === 0 ? (
          <div className="sp-models__empty">
            <p>
              {t("models.empty", { name: spark.name })}
            </p>
            <button type="button" className="btn btn--primary btn--sm" onClick={() => setDialog({ open: true, launcher: null })}>
              <PlusIcon className="h-3.5 w-3.5" />
              {t("models.first")}
            </button>
          </div>
        ) : null}
        {launchers.length > 0 ? (
          <DndContext sensors={sensors} collisionDetection={closestCenter} onDragEnd={onDragEnd}>
            <SortableContext items={launchers.map((l) => l.id)} strategy={verticalListSortingStrategy}>
              <ul className="sp-models__list">{rows}</ul>
            </SortableContext>
          </DndContext>
        ) : null}
        {!online && launchers.length > 0 ? <p className="sp-models__hint">{t("models.offline", { name: spark.name })}</p> : null}
        {actionError || stopFailed ? (
          <p className="sp-models__error" role="alert">
            {stopFailed ? t("models.stopFailed") : actionError}
          </p>
        ) : null}

        {job ? (
          <div className="sp-job">
            <div className="sp-job__bar">
              <div className="sp-job__title">
                <Tag tone={jobTone(job)}>{statusLabels(t)[job.status]}</Tag>
                <span className="sp-job__name">{jobHeadline(job, t)}</span>
                <Elapsed job={job} />
              </div>
              <div className="sp-job__tools">
                {job.status === "running" ? (
                  <button
                    type="button"
                    className="btn btn--sm btn--ghost"
                    onClick={() => void cancel()}
                    title={job.action === "stop" ? t("models.cancelStop") : t("models.stopWatchingHelp")}
                  >
                    {job.action === "stop" ? t("models.cancel") : t("models.stopWatching")}
                  </button>
                ) : null}
                {showTerminal ? (
                  <>
                    <button type="button" className="btn btn--sm btn--ghost" onClick={() => void copyOutput()}>
                      {copied ? t("models.copied") : t("models.copy")}
                    </button>
                    <button type="button" className="sp-iconbtn" aria-label={t("models.expandOutput")} title={t("models.expand")} onClick={() => setExpanded(true)}>
                      <ExpandIcon className="h-3.5 w-3.5" />
                    </button>
                    <button type="button" className="btn btn--sm btn--ghost" onClick={() => setTermOpen(false)}>
                      {t("models.hideOutput")}
                    </button>
                  </>
                ) : (
                  <button type="button" className="btn btn--sm btn--ghost" onClick={() => setTermOpen(true)}>
                    {t("models.showOutput")}
                  </button>
                )}
              </div>
            </div>
            {job.error ? <p className="sp-models__error">{job.error}</p> : null}
            {jobError ? <p className="sp-models__hint">{t("models.lost", { error: jobError })}</p> : null}
            {showTerminal ? (
              <>
                <LiveTerminal lines={lines} partial={partial} running={job.status === "running"} />
                {truncated ? <p className="sp-models__hint">{t("models.truncated")}</p> : null}
              </>
            ) : null}
          </div>
        ) : null}

        <label className="sp-models__pref">
          <input type="checkbox" checked={autoShow} onChange={(e) => toggleAutoShow(e.target.checked)} />
          <span>{t("models.autoShow")}</span>
        </label>
          </>
        ) : null}

        {showMediaTab ? (
          <section className="sp-models__media" aria-label={t("media.title")}>
            {media?.memory ? (
              <div className="sp-models__subhead">
                <span className="sp-models__hint">
                  {t("media.memorySummary", {
                    available: fmtMediaMb(media.memory.available_mb),
                    headroom: fmtMediaMb(media.memory.headroom_mb),
                  })}
                </span>
              </div>
            ) : null}
            {mediaError ? (
              <p className="sp-models__error" role="alert">
                {mediaError}
              </p>
            ) : null}
            <ul className="sp-models__list">{mediaRows}</ul>

            {showPreempt && media?.available ? (
              <div className="sp-models__drawer">
                <div className="sp-models__subhead">
                  <span className="eyebrow">{t("media.preemptTitle")}</span>
                </div>
                <p className="sp-models__hint">{t("media.directDisconnectNotice")}</p>
                <ul className="sp-models__list">
                  {media.deployments.map((dep) => {
                    const toggleDisabled = mediaBusyKey !== null || !dep.enabled || dep.kind === "external-readonly";
                    return (
                      <li key={dep.deployment_id} className="sp-launch sp-launch--media">
                        <div className="sp-launch__main">
                          <div className="sp-launch__title">
                            <b>{dep.display_name}</b>
                            <Tag tone={dep.state === "running" ? "good" : dep.state === "external" ? "info" : "neutral"}>
                              {dep.state}
                            </Tag>
                          </div>
                          <div className="sp-launch__notes">
                            {dep.kind}
                            {dep.disabled_reason ? ` · ${dep.disabled_reason}` : ""}
                            {dep.reason ? ` · ${dep.reason}` : ""}
                          </div>
                        </div>
                        <div className="sp-launch__actions">
                          <button
                            type="button"
                            className={dep.allow_media_preempt ? "btn btn--sm btn--primary" : "btn btn--sm"}
                            disabled={toggleDisabled}
                            onClick={() =>
                              void runMediaAction(`preempt:${dep.deployment_id}`, () =>
                                updateDeploymentPreempt(
                                  sparkId,
                                  dep.deployment_id,
                                  !dep.allow_media_preempt,
                                  "sparkDash UI toggle"
                                )
                              )
                            }
                          >
                            {dep.allow_media_preempt ? t("media.preemptOn") : t("media.preemptOff")}
                          </button>
                        </div>
                      </li>
                    );
                  })}
                </ul>
                <div className="sp-models__binding">
                  <span className="sp-models__hint">{t("media.bindingTitle")}</span>
                  <div className="sp-models__binding-row">
                    <input
                      type="text"
                      className="sp-input"
                      value={bindPrincipal}
                      onChange={(e) => setBindPrincipal(e.target.value)}
                      aria-label={t("media.bindingPrincipal")}
                    />
                    <select
                      className="sp-input"
                      value={bindDeployment}
                      onChange={(e) => setBindDeployment(e.target.value)}
                      aria-label={t("media.bindingDeployment")}
                    >
                      {media.deployments.map((d) => (
                        <option key={d.deployment_id} value={d.deployment_id}>
                          {d.deployment_id}
                        </option>
                      ))}
                    </select>
                    <button
                      type="button"
                      className="btn btn--sm btn--primary"
                      disabled={mediaBusyKey !== null || !bindPrincipal.trim() || !bindDeployment}
                      onClick={() =>
                        void runMediaAction(`bind:${bindPrincipal}`, () =>
                          updateCallerBinding(sparkId, bindPrincipal.trim(), bindDeployment, "sparkDash UI")
                        )
                      }
                    >
                      {t("media.bindingSave")}
                    </button>
                  </div>
                  {media.caller_bindings.length > 0 ? (
                    <ul className="sp-models__bindings">
                      {media.caller_bindings.map((b) => (
                        <li key={b.principal} className="mono">
                          {b.principal} → {b.deployment_id}
                        </li>
                      ))}
                    </ul>
                  ) : null}
                </div>
              </div>
            ) : null}

            {showGuide && media?.available ? (
              <div className="sp-models__drawer">
                <div className="sp-models__subhead">
                  <span className="eyebrow">{t("media.guideTitle")}</span>
                </div>
                <p className="sp-models__hint">{t("media.guideHint")}</p>
                <div className="sp-models__snippet">
                  <div className="sp-models__snippet-head">
                    <span>DSH (~/.dsh/cordis.patch.yml)</span>
                    <button type="button" className="btn btn--sm" onClick={() => void copyMcp("dsh", MCP_SNIPPET_DSH)}>
                      {copiedMcp === "dsh" ? t("media.copied") : t("media.copy")}
                    </button>
                  </div>
                  <pre className="mono">{MCP_SNIPPET_DSH}</pre>
                </div>
                <div className="sp-models__snippet">
                  <div className="sp-models__snippet-head">
                    <span>Claude Code (~/.claude.json)</span>
                    <button
                      type="button"
                      className="btn btn--sm"
                      onClick={() => void copyMcp("claude", MCP_SNIPPET_CLAUDE)}
                    >
                      {copiedMcp === "claude" ? t("media.copied") : t("media.copy")}
                    </button>
                  </div>
                  <pre className="mono">{MCP_SNIPPET_CLAUDE}</pre>
                </div>
              </div>
            ) : null}
          </section>
        ) : null}
      </div>

      <LlmLauncherDialog
        open={dialog.open}
        sparkId={sparkId}
        sparkName={spark.name}
        launcher={dialog.launcher}
        onClose={() => setDialog((d) => ({ ...d, open: false }))}
        onSaved={() => {
          invalidateLaunchers(sparkId);
          void refresh(true);
        }}
      />
      <TerminalModal
        open={expanded && Boolean(job)}
        title={job ? jobHeadline(job, t) : t("models.output")}
        lines={lines}
        partial={partial}
        running={job?.status === "running"}
        onClose={() => setExpanded(false)}
      />
    </Panel>
  );
}
