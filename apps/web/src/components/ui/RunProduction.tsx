/**
 * RunProduction — a Workflow run shown as the thing it is making.
 *
 * A Workflow that declares `production` on its trigger (see
 * workflow_production.py) is shown as its stages, how far along it is and how
 * long is left, and its units (scenes, slides, sections) on a timeline, each
 * becoming its clip as it is made. Picking a unit opens it to watch, adjust,
 * regenerate or switch versions. Nothing here is specific to one kind of video:
 * the stages, the unit's name, its fields and the lanes under it all come from
 * the Workflow's configuration.
 */
import { useMutation, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { api, type MediaJob } from "../../lib/api";
import { useDocumentThumbnail } from "./useDocumentThumbnail";
import { useMediaPlaybackUrl } from "./useMediaPlaybackUrl";
import { t } from "../../lib/i18n";
import type { ResultFileMetadata } from "../../lib/resultFiles";
import GeneratedFileCard from "../GeneratedFileCard";
import Button from "./Button";
import Textarea from "./Textarea";
import MediaJobCard, { phaseOf, remainingLabel } from "./MediaJobCard";
import { clipLines } from "./RunMediaClips";
import "./RunProduction.css";
import { displayReadInterval } from "../../lib/readRefreshPolicy";
import { usePageVisible } from "../../lib/usePageVisible";
import { scheduleMediaRunRead } from "../../lib/mediaRunReadScheduler";
import { runPercent, stageShare, stageStates, type StepState } from "../../lib/runProductionProgress";

export type RunProductionConfig = {
  /** What the run makes: its units' media jobs are of this kind and its finished whole plays as one. */
  media?: "video" | "audio" | "image";
  unit: { name: string };
  lanes: Array<{ key: string; label: string }>;
  /** ``reused``: a revision keeps this stage's result, so it counts as done. */
  stages: Array<{ label: string; steps: string[]; counts_units: boolean; weight: number; reused?: boolean }>;
  units: Array<{ id: string; title: string; duration_s: number | null; lanes: Record<string, string> }>;
  /** The finished whole, once the run has saved it to Knowledge. */
  final?: { document_id: string; name: string };
  /** Units the run rendered itself (a still end card): finished without a media job. */
  units_made_locally?: Array<{ unit_id: string; document_id: string; name: string }>;
  /** How a finished result is changed (a later version starts from this step). */
  revise?: { from_step: string[]; notes_input: string; versions_input?: string };
};

/** How far into making one clip a job is, when its model gives no percentage. */
const PHASE_SHARE: Record<string, number> = { queued: 0, submitting: 0.1, generating: 0.5, saving: 0.9, done: 1 };

/** The newest finished version of a unit's clip: what plays for it. ``jobs`` are newest first. */
function latestFinished(line: { root: MediaJob; latest: MediaJob }, jobs: MediaJob[]): MediaJob | undefined {
  if (line.latest.status === "completed") return line.latest;
  return jobs.find((job) => (job.lineage_root || job.id) === line.root.id && job.status === "completed");
}

/** A clip version still being made. */
function inFlight(job: MediaJob): boolean {
  return job.status === "pending" || job.status === "processing";
}

// Eases a shown number to its new value, so progress counts up instead of jumping.
function useCountUp(target: number): number {
  const [shown, setShown] = useState(target);
  const from = useRef(target);
  useEffect(() => {
    const start = from.current;
    if (start === target || typeof window === "undefined" || window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) {
      from.current = target;
      setShown(target);
      return;
    }
    const began = performance.now();
    let frame = 0;
    const step = (now: number) => {
      const progress = Math.min(1, (now - began) / 600);
      const value = Math.round(start + (target - start) * (1 - (1 - progress) ** 3));
      from.current = value;
      setShown(value);
      if (progress < 1) frame = requestAnimationFrame(step);
    };
    frame = requestAnimationFrame(step);
    return () => cancelAnimationFrame(frame);
  }, [target]);
  return shown;
}

/** A clip the run rendered itself (no media job): its picture, and the clip once asked to play. */
function LocalClip({ documentId }: { documentId: string }) {
  const [play, setPlay] = useState(false);
  const src = useMediaPlaybackUrl(documentId, null, play);
  const thumbnail = useDocumentThumbnail(documentId, "clip.mp4");
  return <div className="run-production__local-clip">
    {src ? <video src={src} poster={thumbnail.src || undefined} controls autoPlay playsInline />
      : <button type="button" onClick={() => setPlay(true)} aria-label={t("component.run_production.play_clip")}>
        {thumbnail.src && <img src={thumbnail.src} alt="" onError={thumbnail.onError} />}
        <span>{t("component.run_production.play_clip")}</span>
      </button>}
    <small>{t("component.run_production.made_locally")}</small>
  </div>;
}

function ClipFrame({ documentId }: { documentId?: string | null }) {
  const thumbnail = useDocumentThumbnail(documentId, "clip.mp4");
  return thumbnail.src ? <img src={thumbnail.src} alt="" loading="lazy" decoding="async" onError={thumbnail.onError} /> : null;
}

/** ``playable``: the unit has a clip, a generated one (``url``) or one the run rendered itself (``documentId`` only). */
type PreviewUnit = { id: string; documentId?: string | null; url: string | null; playable: boolean; seconds: number; text: string };

/**
 * The video so far, played through in unit order: each finished unit's clip,
 * and for a unit not made yet its planned text for as long as it will last.
 */
function PreviewPlayer({ units, current, onCurrent }: {
  units: PreviewUnit[];
  current: number;
  onCurrent: (index: number) => void;
}) {
  const [playing, setPlaying] = useState(false);
  const unit = units[current];
  const [loadedUnit, setLoadedUnit] = useState<string | null>(null);
  // Reloading the preview reads the clip again; it never makes a new one.
  const [reload, setReload] = useState(0);
  const [brokenUnit, setBrokenUnit] = useState<string | null>(null);
  const src = useMediaPlaybackUrl(unit?.documentId, unit?.url, playing || loadedUnit === unit?.id, reload);
  const thumbnail = useDocumentThumbnail(unit?.documentId, "clip.mp4");
  const videoRef = useRef<HTMLVideoElement | null>(null);
  // An empty source is a clip that could not be read, not one still loading.
  const broken = unit != null && (brokenUnit === unit.id || (unit.playable && src === ""));
  useEffect(() => {
    if (playing && unit) setLoadedUnit(unit.id);
  }, [playing, unit?.id]);
  useEffect(() => {
    if (broken) setPlaying(false);
  }, [broken]);
  const advance = () => {
    if (current + 1 < units.length) onCurrent(current + 1);
    else { setPlaying(false); onCurrent(0); }
  };
  // A unit without its clip yet holds its planned text for its length. Set once
  // per unit: the page re-renders every second while the run works.
  useEffect(() => {
    if (!playing || !unit || unit.playable) return;
    const timer = window.setTimeout(advance, Math.max(2, Math.min(unit.seconds, 15)) * 1000);
    return () => window.clearTimeout(timer);
  }, [playing, unit?.id, unit?.playable]);
  useEffect(() => {
    const video = videoRef.current;
    if (!video) return;
    if (playing) void video.play().catch(() => setPlaying(false));
    else video.pause();
  }, [playing, src]);
  if (!unit) return null;
  return <div className="run-production__player">
    <div className="run-production__screen">
      {broken
        ? <div className="run-production__screen-message" role="status">
          <p>{t("component.run_production.preview_failed")}</p>
          <Button size="sm" variant="outline" onClick={() => { setBrokenUnit(null); setReload((value) => value + 1); }}>
            {t("component.run_production.reload_preview")}
          </Button>
        </div>
        : unit.playable && src
          ? <video ref={videoRef} src={src} poster={thumbnail.src || undefined} playsInline preload="metadata"
            onEnded={advance} onError={() => setBrokenUnit(unit.id)} />
          : thumbnail.src ? <img src={thumbnail.src} alt="" onError={thumbnail.onError} />
            : <p className="run-production__screen-text">{unit.playable ? t("component.run_production.clip_ready")
              : unit.text || t("component.run_production.no_picture")}</p>}
      {/* The parts so far are not the finished result. */}
      <span className="run-production__draft">{t("component.run_production.draft")}</span>
    </div>
    <div className="run-production__player-bar">
      <button type="button" onClick={() => setPlaying((value) => !value)}>
        {playing ? t("component.run_production.pause") : t("component.run_production.play_so_far")}
      </button>
      <span className="mono">{current + 1} / {units.length}</span>
      <span>{units.filter((item) => item.playable).length < units.length ? t("component.run_production.preview_hint") : ""}</span>
    </div>
  </div>;
}

/**
 * The number a unit id ends with ("scene-03", "block_003", "B03" are all 3), to
 * match clips named another way; a revision suffix ("scene-03-r01") is not it.
 */
function unitNumber(id: string): number | null {
  const match = /(\d+)\D*$/.exec(id.replace(/\.[a-z0-9]+$/i, "").replace(/-(r|take)\d+$/i, ""));
  return match ? Number(match[1]) : null;
}

/**
 * Which planned unit a clip is (as the server's clip_unit_id): its recorded unit id, the unit id its
 * saved name spells out as a whole word (`song-S05-take2`), or else the unit's number.
 */
function clipUnitFor(job: MediaJob, unitIds: string[]): string | null {
  const key = clipUnitKey(job);
  if (unitIds.includes(key)) return key;
  const named = unitIds.filter((id) => new RegExp(
    `(?<![A-Za-z0-9])${id.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}(?![A-Za-z0-9])`, "i").test(key));
  if (named.length === 1) return named[0];
  const number = unitNumber(key);
  const numbered = unitIds.filter((id) => number != null && unitNumber(id) === number);
  return numbered.length === 1 ? numbered[0] : null;
}

/** Which unit a clip is: its unit id, else the name it was saved under. */
function clipUnitKey(job: MediaJob): string {
  if (job.unit_id) return job.unit_id;
  const name = String(job.params?.output_name || "").split("/").pop() || "";
  return name.replace(/\.[a-z0-9]+$/i, "").replace(/-(r|take)\d+$/i, "");
}

/**
 * Changing the finished whole: say what should change, or bring in the unit
 * versions picked since. Either makes the next version; this one is kept.
 */
function RevisePanel({ runId, unitName, media, changed, unitVersions, onStarted }: {
  runId: string;
  unitName: string;
  /** What the whole is, so the example change reads like one for it (a picture has no scenes). */
  media: "video" | "audio" | "image";
  /** Units with a newer version than this result; 0 when the Workflow takes no picked versions. */
  changed: number;
  unitVersions: Record<string, string>;
  onStarted: (runId: string) => void;
}) {
  const [notes, setNotes] = useState("");
  const revise = useMutation({
    mutationFn: (withNotes: boolean) => api.workflows.reviseRun(runId, {
      notes: withNotes ? notes.trim() : "", unit_versions: unitVersions,
    }),
    // A note not sent with this change stays for the next one.
    onSuccess: (created, withNotes) => { if (withNotes) setNotes(""); onStarted(created.id); },
  });
  return <div className="run-production__revise">
    {changed > 0 && <div className="run-production__changed">
      <span>{t("component.run_production.units_changed", { count: changed, unit: unitName })}</span>
      <Button size="sm" variant="primary" loading={revise.isPending && revise.variables === false} disabled={revise.isPending}
        onClick={() => revise.mutate(false)}>{t("component.run_production.update_whole")}</Button>
    </div>}
    <Textarea
      value={notes}
      rows={2}
      placeholder={t(media === "image" ? "component.run_production.revise_placeholder_image"
        : media === "audio" ? "component.run_production.revise_placeholder_audio" : "component.run_production.revise_placeholder")}
      ariaLabel={t("component.run_production.revise_label")}
      onChange={(event) => setNotes(event.target.value)}
    />
    <div className="run-production__revise-actions">
      <Button size="sm" variant={changed > 0 ? "outline" : "primary"} loading={revise.isPending && revise.variables === true}
        disabled={!notes.trim() || revise.isPending} onClick={() => revise.mutate(true)}>
        {t("component.run_production.revise")}
      </Button>
      <small>{t("component.run_production.revise_hint")}</small>
    </div>
    {revise.error && <p role="alert" className="run-production__error">
      {revise.error instanceof Error ? revise.error.message : t("component.run_production.revise_failed")}
    </p>}
  </div>;
}

function combineFamilyClips(results: Array<{ data?: MediaJob[] }>): MediaJob[] {
  return results.flatMap((query) => query.data || [])
    .sort((a, b) => String(b.created_at || "").localeCompare(String(a.created_at || "")));
}

type FamilyRun = { id: string; status: string; started_at?: string | null; created_at?: string | null; completed_at?: string | null };

export default function RunProduction({
  runId, config, steps, currentStepId, status, startedAt, finalResult, canRevise, waitingOnPerson = false, onOpenRun,
}: {
  runId: string;
  config: RunProductionConfig;
  steps: StepState[];
  currentStepId: string | null;
  status: string;
  startedAt?: string | null;
  /** The finished whole (a video, a song), once the run has made it: the view leads with it. */
  finalResult?: ResultFileMetadata & { reference: string } | null;
  /** The person may change this run's result (its Workflow declares how, and they control the run). */
  canRevise?: boolean;
  /** The run finished asking the person for something (needs input, a revision) instead of a result. */
  waitingOnPerson?: boolean;
  /** Show another version (run) of this result. */
  onOpenRun?: (runId: string) => void;
}) {
  // A run that finished asking the person stopped where it asked: it is not a
  // finished result, and the stages after that one were not made.
  const finished = status === "completed" && !waitingOnPerson;
  const stageStatus = waitingOnPerson ? "cancelled" : status;
  // A paused run (waiting on media, a timer or a review) still reads as working;
  // only its own reads slow down.
  const running = !["completed", "failed", "cancelled"].includes(status);
  const paused = status === "paused";
  const advancing = running && !paused;
  const visible = usePageVisible();
  const queryClient = useQueryClient();
  // A stopped run's panel already says so; how far it got shows in its stages.
  const stopped = status === "failed" || status === "cancelled" || waitingOnPerson;
  // Every version of this result is a run of one family; a later version reuses
  // the units it did not change, so their clips come from the earlier runs.
  const family = useQuery({
    queryKey: ["workflow-run-family", runId],
    queryFn: ({ signal }) => api.workflows.getRunFamily(runId, AbortSignal.any([signal, AbortSignal.timeout(15_000)])) as Promise<FamilyRun[]>,
    enabled: visible,
    staleTime: advancing ? 0 : 30_000,
    // A completed parent can later gain a retried family member. Reconcile its
    // membership at a low rate so that member becomes eligible for a read.
    refetchInterval: (query) => displayReadInterval(query.state, advancing ? 20_000 : paused ? 60_000 : 120_000),
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: true,
  });
  const familyIds = useMemo(() => {
    const ids = (family.data || []).map((item) => item.id);
    return ids.includes(runId) ? ids : [...ids, runId];
  }, [family.data, runId]);
  const familyById = useMemo(() => new Map((family.data || []).map((member) => [member.id, member])), [family.data]);
  const terminalReconcileMs = familyIds.length > 12 ? 300_000 : familyIds.length > 4 ? 180_000 : 120_000;
  const eventTimer = useRef<number | null>(null);
  const pendingEventRuns = useRef(new Set<string>());
  const pendingUnknownEvent = useRef(false);
  const lastUnknownReconcileAt = useRef(0);
  // Per-run keys let this family view share its current run's read with
  // RunMediaClips instead of maintaining a second aggregate cache.
  const data = useQueries({
    combine: combineFamilyClips,
    queries: familyIds.map((id) => ({
      queryKey: ["media-jobs", "run", id],
      queryFn: ({ signal }: { signal: AbortSignal }) => scheduleMediaRunRead(
        signal,
        () => api.mediaJobs.forRun(id, AbortSignal.any([signal, AbortSignal.timeout(15_000)])),
        id === runId || ["pending", "queued", "running"].includes(familyById.get(id)?.status || "") ? 0 : 1,
      ),
      enabled: visible,
      refetchInterval: (query: { state: { data?: MediaJob[]; status?: string; error?: unknown } }) => {
        const mediaActive = query.state.data?.some((job) => ["pending", "processing"].includes(job.status));
        const runActive = ["pending", "queued", "running"].includes(familyById.get(id)?.status || "");
        const current = id === runId;
        const normal = mediaActive || (current && advancing) || runActive
          ? 15_000
          : current && paused ? 60_000 : terminalReconcileMs;
        return displayReadInterval(query.state, normal);
      },
      refetchIntervalInBackground: false,
      refetchOnWindowFocus: true,
    })),
  });
  // Event subscription reads the latest values through refs so a re-render
  // (the elapsed clock ticks every second) never clears a pending flush.
  const eventScope = useRef({ known: new Set<string>(), familyIds, runId, visible });
  eventScope.current = { known: new Set(data.map((job) => job.id)), familyIds, runId, visible };
  // Socket messages can arrive in bursts. Coalesce a matching family update;
  // messages without a run id only cause one bounded current-run reconciliation.
  useEffect(() => {
    const flush = () => {
      eventTimer.current = null;
      const ids = [...pendingEventRuns.current];
      pendingEventRuns.current.clear();
      const { runId } = eventScope.current;
      for (const id of ids) void queryClient.invalidateQueries({ queryKey: ["media-jobs", "run", id] }, { cancelRefetch: false });
      if (pendingUnknownEvent.current) {
        pendingUnknownEvent.current = false;
        void queryClient.invalidateQueries({ queryKey: ["workflow-run-family", runId] }, { cancelRefetch: false });
        void queryClient.invalidateQueries({ queryKey: ["media-jobs", "run", runId] }, { cancelRefetch: false });
      }
    };
    const schedule = () => {
      if (eventTimer.current !== null) return;
      eventTimer.current = window.setTimeout(flush, 500);
    };
    const onEvent = (event: Event) => {
      const update = (event as CustomEvent<Partial<MediaJob>>).detail;
      const { known, familyIds, visible } = eventScope.current;
      if (!visible || !update) return;
      if (update.run_id && update.id && !known.has(update.id) && familyIds.includes(update.run_id)) {
        pendingEventRuns.current.add(update.run_id);
        schedule();
        return;
      }
      if (!update.run_id && Date.now() - lastUnknownReconcileAt.current >= 15_000) {
        lastUnknownReconcileAt.current = Date.now();
        pendingUnknownEvent.current = true;
        schedule();
      }
    };
    window.addEventListener("manor:media-job-update", onEvent);
    return () => {
      window.removeEventListener("manor:media-job-update", onEvent);
      if (eventTimer.current !== null) window.clearTimeout(eventTimer.current);
      eventTimer.current = null;
    };
  }, [queryClient]);

  const media = config.media || "video";
  const lines = useMemo(() => clipLines(data.filter((job) => job.kind === media)), [data, media]);
  const finishedIds = useMemo(
    () => new Set(data.filter((job) => job.status === "completed").map((job) => job.lineage_root || job.id)),
    [data],
  );
  // Without a plan the parts are the clips the run made, not its attempts.
  const planned = config.units.length > 0;
  // Units come from the run's plan; a clip finds its unit by id, by the number
  // its id ends with, or else by order. The newest clip of a unit wins.
  const units = useMemo(() => {
    const oldestFirst = [...lines].sort((a, b) => String(a.root.created_at || "").localeCompare(String(b.root.created_at || "")));
    if (!planned) {
      // A request that failed without a clip is an attempt, and a clip saved again
      // under its part's name is a new version of that part: neither adds a part.
      // A part shows its newest clip, or the one being made while it has none.
      const made = new Map<string, (typeof lines)[number]>();
      for (const line of oldestFirst) {
        const finishedLine = finishedIds.has(line.root.id);
        if (!finishedLine && !inFlight(line.latest)) continue;
        const key = clipUnitKey(line.root) || line.root.id;
        const shown = made.get(key);
        if (!shown || finishedLine || !finishedIds.has(shown.root.id)) made.set(key, line);
      }
      return [...made].map(([id, line]) => ({
        id, title: "", duration_s: line.root.duration_seconds || null, lanes: {} as Record<string, string>, line,
      }));
    }
    const unitIds = config.units.map((unit) => unit.id);
    const byUnit = new Map<string, (typeof lines)[number]>();
    for (const line of oldestFirst) {
      const id = clipUnitFor(line.root, unitIds);
      if (id) byUnit.set(id, line);
    }
    const keyed = oldestFirst.some((line) => clipUnitKey(line.root));
    return config.units.map((unit, index) => ({
      ...unit, line: byUnit.get(unit.id) || (!keyed ? oldestFirst[index] : undefined),
    }));
  }, [config.units, finishedIds, lines, planned]);
  // A unit whose newer version is being made counts as being made, though an earlier one is ready.
  const unitShare = (line?: { root: MediaJob; latest: MediaJob }) => !line ? 0
    : finishedIds.has(line.root.id) && !inFlight(line.latest) ? 1 : PHASE_SHARE[phaseOf(line.latest)] ?? 0;

  const states = stageStates(config.stages, steps, currentStepId, stageStatus);
  // A unit with no media of its own (a song's section, made in one go with the
  // track) is made once the run is, or once the stage that makes units is done.
  const unitsMade = finished || states.some((state, index) => config.stages[index].counts_units && state === "done");
  const madeLocally = new Set((config.units_made_locally || []).map((item) => item.unit_id));
  const unitDone = (unit: { id: string; line?: { root: MediaJob; latest: MediaJob } }) => unit.line
    ? (finishedIds.has(unit.line.root.id) && !inFlight(unit.line.latest)) || madeLocally.has(unit.id)
    : unitsMade || madeLocally.has(unit.id);
  const doneUnits = units.filter(unitDone).length;
  const unitStarts = units.reduce<number[]>((starts, unit, index) =>
    [...starts, index ? starts[index - 1] + (units[index - 1].duration_s || 0) : 0], []);
  const [seek, setSeek] = useState<{ at: number; n: number } | null>(null);
  const unitsShare = (index: number) => config.stages[index].counts_units && units.length
    ? units.reduce((sum, unit) => sum + (madeLocally.has(unit.id) ? 1 : unitShare(unit.line)), 0) / units.length
    : null;
  const shares = config.stages.map((stage, index) => stageShare(stage, states[index], steps, unitsShare(index)));
  const percent = finished ? 100 : runPercent(config.stages, shares);

  // Time left while units are being made: the slowest clip in flight, plus the
  // units not started at the pace finished clips took, as many at once as now.
  const making = units.filter((unit) => unit.line && inFlight(unit.line.latest));
  const notStarted = units.filter((unit) => !unit.line && !madeLocally.has(unit.id)).length;
  const took = (data || []).filter((job) => job.status === "completed" && job.started_at && job.completed_at)
    .map((job) => (new Date(job.completed_at!).getTime() - new Date(job.started_at!).getTime()) / 1000);
  const pace = took.length ? took.reduce((a, b) => a + b, 0) / took.length : null;
  const activeIndex = states.findIndex((state, index) => state === "active" && config.stages[index].counts_units);
  const activeCounts = activeIndex >= 0;
  // The estimate covers making the units only; the checks and reviews after
  // them are named instead of being left out of a whole-run "time left".
  const nextStage = activeCounts ? config.stages.slice(activeIndex + 1).find((_, offset) => states[activeIndex + 1 + offset] !== "done") : undefined;
  // No time left is counted while the run waits on the person.
  const remaining = advancing && activeCounts && (making.length || notStarted)
    ? Math.max(0, ...making.map((unit) => unit.line!.latest.eta_seconds ?? pace ?? 0))
      + (notStarted && pace ? Math.ceil(notStarted / Math.max(1, making.length)) * pace : 0)
    : null;

  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!running) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [running]);
  const elapsed = startedAt ? Math.max(0, (now - new Date(startedAt).getTime()) / 1000) : null;

  const [selected, setSelected] = useState<string | null>(null);
  const picked = units.find((unit) => unit.id === selected) || null;
  // An opened unit keeps the snapshot it was opened with, so polling does not
  // reset its card; opening it again takes its newest version.
  const opened = useRef(new Map<string, string>());
  if (picked?.line && !opened.current.has(picked.line.root.id)) {
    opened.current.set(picked.line.root.id, JSON.stringify(picked.line.latest));
  }
  const totalSeconds = units.reduce((sum, unit) => sum + (unit.duration_s || 0), 0);
  const [playhead, setPlayhead] = useState(0);
  // A unit the run rendered itself (a still end card) has its Knowledge file instead of a media job.
  const localClips = new Map((config.units_made_locally || []).map((item) => [item.unit_id, item]));
  const preview: PreviewUnit[] = units.map((unit) => {
    const made = unit.line ? latestFinished(unit.line, data || []) : undefined;
    const local = made ? undefined : localClips.get(unit.id);
    return {
    id: unit.id,
    documentId: made?.document_id || local?.document_id || null,
    url: made?.result_url || null,
    playable: Boolean(made?.result_url || local?.document_id),
    seconds: unit.duration_s || 5,
    text: [unit.title, ...config.lanes.map((lane) => unit.lanes[lane.key])].filter(Boolean).join(" — "),
  };
  });

  // Versions of the whole: the family's finished runs, oldest first, plus one in the making.
  const familyRuns = [...(family.data || [])].sort((a, b) =>
    String(a.started_at || a.created_at || "").localeCompare(String(b.started_at || b.created_at || "")));
  const versions = familyRuns.filter((item) => item.status === "completed" || item.id === runId
    || ["pending", "running", "paused"].includes(item.status));
  const thisRun = familyRuns.find((item) => item.id === runId);
  // A unit whose chosen clip is newer than this version was made changed after it.
  const chosen = units.map((unit) => ({ unit, job: unit.line ? latestFinished(unit.line, data || []) : undefined }));
  const madeAt = thisRun?.completed_at ? new Date(thisRun.completed_at).getTime() : null;
  const changedUnits = madeAt == null ? [] : chosen.filter(({ job }) => job?.created_at && new Date(job.created_at).getTime() > madeAt);
  // A cancelled later attempt made nothing, so it does not take the place of this version.
  const standing = familyRuns.filter((item) => item.status !== "cancelled" || item.id === runId);
  const isLatest = !standing.length || standing[standing.length - 1].id === runId;
  // A run that stopped to ask the person has no result to change yet: what it
  // asks for is answered first.
  const reviseOpen = Boolean(finished && canRevise && config.revise && isLatest);
  // Picked unit versions reach the next version only through the input the Workflow declares for them.
  const takesVersions = Boolean(config.revise?.versions_input);

  const shownPercent = useCountUp(percent);
  // The stage at work; while a kept stage's routing step reruns, the first stage still to do.
  const activeStage = config.stages[states.indexOf("active")] || config.stages[states.indexOf("pending")];

  return <section className="run-production" data-running={running || undefined} aria-label={t("component.run_production.title")}>
    {finalResult
      ? <div className="run-production__final"><GeneratedFileCard file={finalResult} seek={seek} /></div>
      : units.length > 0 && preview.some((unit) => unit.playable) && <PreviewPlayer
        units={preview} current={Math.min(playhead, preview.length - 1)}
        onCurrent={setPlayhead}
      />}
    {versions.length > 1 && <div className="run-production__versions" role="group" aria-label={t("component.run_production.versions")}>
      {versions.map((item, index) => <button
        key={item.id} type="button" aria-pressed={item.id === runId}
        onClick={() => item.id !== runId && onOpenRun?.(item.id)}
      >
        {t("component.run_production.version", { n: index + 1 })}{item.status !== "completed" ? " …" : ""}
      </button>)}
    </div>}
    {reviseOpen && <RevisePanel
      runId={runId}
      unitName={config.unit.name}
      media={media}
      changed={takesVersions ? changedUnits.length : 0}
      // Only the units picked since this version: the rest are as it made them.
      unitVersions={Object.fromEntries(changedUnits.map(({ unit, job }) => [unit.id, job!.id]))}
      onStarted={(id) => onOpenRun?.(id)}
    />}
    {/* A finished whole speaks for itself: its stages and 100% add nothing under it. */}
    {!stopped && !(finished && finalResult) && <div className="run-production__head">
      <strong className="mono">{shownPercent}%</strong>
      <span>{finished ? t("component.run_production.finished")
        : remaining != null && remaining > 0
          ? `${config.unit.name}: ${remainingLabel(remaining)}${nextStage ? ` · ${t("component.run_production.then_stage", { stage: nextStage.label })}` : ""}`
          : status === "queued" ? t("component.workspace_app_view.queued")
            // The page passes "paused" only for a wait on the person (background waits read as queued).
            : paused ? t("component.run_production.waiting_for_you")
              // The panel's heading already says it is working: name the stage it works in.
              : running ? activeStage?.label || t("component.run_production.working") : ""}</span>
      {/* The clock counts working time; it stops while the run waits on the person. */}
      {elapsed != null && advancing && <span className="mono run-production__elapsed">{Math.floor(elapsed / 60)}:{String(Math.floor(elapsed % 60)).padStart(2, "0")}</span>}
    </div>}
    {!(finished && finalResult) && <ol className="run-production__stages">
      {config.stages.map((stage, index) => <li key={stage.label} data-state={states[index]} style={{ flexGrow: stage.weight }}>
        <span className="run-production__bar"><span style={{ width: `${Math.round(shares[index] * 100)}%` }} /></span>
        <span className="run-production__stage-label">{stage.label}</span>
        <span className="sr-only">{t(`component.run_production.stage_${states[index]}`)}</span>
      </li>)}
    </ol>}

    {units.length > 0 && <>
      <div className="workspace-app-flow__files-heading">
        <h4>{config.unit.name}</h4>
        {/* Without a plan there is no total to count against: say how many clips are saved. */}
        <span className="mono">{planned ? `${doneUnits} / ${units.length}` : t("component.run_production.clips_saved", { count: units.length })}
          {totalSeconds ? ` · ${Math.round(totalSeconds)}s` : ""}</span>
      </div>
      <div className="run-production__timeline" role="listbox" aria-label={config.unit.name}>
        {units.map((unit, index) => {
          const line = unit.line;
          const shown = line ? latestFinished(line, data || []) : undefined;
          const done = unitDone(unit);
          const lastFailed = line?.latest.status === "failed" && !shown;
          // While the run still works it sends a failed take again: that reads as trying again, not failed.
          const retrying = lastFailed && advancing;
          const failed = lastFailed && !advancing;
          const share = unitShare(line);
          const state = done ? "done" : failed ? "failed" : retrying ? "retrying" : line ? "making" : "planned";
          return <button
            key={unit.id}
            type="button"
            role="option"
            aria-selected={selected === unit.id}
            className="run-production__unit"
            data-state={state}
            data-playing={!finalResult && index === playhead || undefined}
            // Every part is the same size; its length is written under it.
            style={{ flexGrow: 1, "--unit-index": index } as CSSProperties}
            onClick={() => {
              setPlayhead(index);
              if (selected !== unit.id && line) opened.current.delete(line.root.id);
              setSelected(selected === unit.id ? null : unit.id);
              // A section of a finished track plays from where it starts.
              if (finalResult && media !== "video") setSeek((last) => ({ at: unitStarts[index], n: (last?.n || 0) + 1 }));
            }}
          >
            <span className="run-production__frame">
              {shown?.result_url || localClips.has(unit.id)
                ? <ClipFrame documentId={shown?.document_id || localClips.get(unit.id)?.document_id} />
                : <span className="run-production__sketch">{unit.title || unit.lanes[config.lanes[0]?.key] || ""}</span>}
              <span className="run-production__index mono">{index + 1}</span>
              {state === "making" && <span className="run-production__unit-bar"><span style={{ width: `${Math.max(6, share * 100)}%` }} /></span>}
            </span>
            <span className="run-production__unit-state">{done ? t("component.video_card.phase_done")
              : failed ? t("component.video_card.phase_failed")
                : retrying ? t("component.run_production.retrying")
                  : line ? t(`component.video_card.phase_${phaseOf(line.latest)}`)
                  : t("component.run_production.planned")}
              {unit.duration_s ? <span className="mono"> · {unit.duration_s}s</span> : null}</span>
            {config.lanes.map((lane) => unit.lanes[lane.key]
              ? <span key={lane.key} className="run-production__lane" title={`${lane.label}: ${unit.lanes[lane.key]}`}>{unit.lanes[lane.key]}</span>
              : null)}
          </button>;
        })}
      </div>
      {picked && <div className="run-production__unit-detail">
        <div className="workspace-app-flow__files-heading">
          <h4>{config.unit.name} {units.indexOf(picked) + 1}</h4>
          {picked.title && <span>{picked.title}</span>}
        </div>
        {config.lanes.map((lane) => picked.lanes[lane.key]
          ? <p key={lane.key}><small>{lane.label}</small><br />{picked.lanes[lane.key]}</p> : null)}
        {picked.line
          ? <MediaJobCard key={picked.line.root.id} resultJson={opened.current.get(picked.line.root.id) || "{}"} />
          : localClips.has(picked.id)
            ? <LocalClip documentId={localClips.get(picked.id)!.document_id} />
            : <p className="run-production__hint">{t("component.run_production.not_started")}</p>}
      </div>}
    </>}
  </section>;
}
