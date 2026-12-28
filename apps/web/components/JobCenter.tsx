"use client";

import { useEffect, useState } from "react";

export interface StudioJob {
  job_id: string;
  kind: string;
  /** Lo que hace, dicho para quien lo pidió. */
  label?: string;
  /** Encargo del que forma parte. `held`: parado porque falló un paso anterior. */
  plan?: { id: string; step: number; total: number; held: boolean } | null;
  state: string;
  cancel_requested: boolean;
  stage: string | null;
  detail: string | null;
  progress: number;
  retries: number;
  error: string | null;
  estimated_stages: string[];
  stage_results: Record<string, unknown>;
  compute_boot_id: string | null;
  compute_phase: string | null;
  compute_timeline: Array<{
    name: string;
    occurred_at: string;
    source: string;
    boot_id: string | null;
  }>;
  created_at: string | null;
  updated_at: string | null;
}

export const TERMINAL_JOB_STATES = new Set(["completed", "failed", "cancelled"]);

const COMPUTE_PHASE_LABELS: Record<string, string> = {
  job_committed: "Preparing analysis",
  activation_sent: "Preparing engines",
  arm_start_accepted: "Analyzing structure",
  vm_running: "Analyzing curvature",
  guest_agent_ready: "Adjusting parameters",
  data_disk_mounted: "Preparing components",
  nvidia_ready: "Calibrating signals",
  docker_ready: "Checking harmonies",
  engine_process_started: "Starting the music engine",
  model_load_started: "Loading the analysis model",
  model_ready: "Completing preparation",
  job_claimed: "Organizing processing",
  inference_started: "Processing audio",
};

const COMPUTE_PHASE_DETAILS: Record<string, string> = {
  job_committed: "Preparing the work session…",
  activation_sent: "Checking the audio structure…",
  arm_start_accepted: "Analyzing curvature…",
  vm_running: "Preparing the music engines…",
  guest_agent_ready: "Adjusting initial parameters…",
  data_disk_mounted: "Organizing analysis components…",
  nvidia_ready: "Calibrating the signal flow…",
  docker_ready: "Checking the music configuration…",
  engine_process_started: "Starting the selected engine…",
  model_load_started: "Preparing the analysis model…",
  model_ready: "Completing checks…",
  job_claimed: "Preparation is almost complete…",
};

const JOB_STATE_LABELS: Record<string, string> = {
  waiting_for_compute: "PREPARING",
  pending: "WAITING",
  queued: "QUEUED",
  running: "PROCESSING",
  retrying: "RETRYING",
  completed: "COMPLETED",
  failed: "FAILED",
  cancelled: "CANCELLED",
};

function jobPhaseLabel(job: StudioJob): string {
  if (job.compute_phase && !TERMINAL_JOB_STATES.has(job.state)) {
    return COMPUTE_PHASE_LABELS[job.compute_phase] ?? job.compute_phase;
  }
  return job.stage ?? "complete";
}

export function jobTitle(job: StudioJob): string {
  return job.label || jobPhaseLabel(job);
}

function jobDetailLabel(job: StudioJob): string | null {
  if (job.compute_phase && job.compute_phase !== "inference_started") {
    return COMPUTE_PHASE_DETAILS[job.compute_phase] ?? "Preparing processing…";
  }
  return job.detail;
}

function formatElapsedTime(startMs: number, endMs: number): string {
  const totalSeconds = Math.max(0, Math.floor((endMs - startMs) / 1000));
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  if (hours > 0) {
    return `${hours}:${minutes.toString().padStart(2, "0")}:${seconds.toString().padStart(2, "0")}`;
  }
  return `${minutes.toString().padStart(2, "0")}:${seconds.toString().padStart(2, "0")}`;
}

export function JobElapsedTime({ job }: { job: StudioJob }) {
  const terminal = TERMINAL_JOB_STATES.has(job.state);
  const [nowMs, setNowMs] = useState(() => Date.now());

  useEffect(() => {
    if (terminal) return;
    setNowMs(Date.now());
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [terminal]);

  if (!job.created_at) return <time title="Elapsed time">—</time>;
  const startMs = Date.parse(job.created_at);
  const terminalMs = job.updated_at ? Date.parse(job.updated_at) : Number.NaN;
  const endMs = terminal && Number.isFinite(terminalMs) ? terminalMs : nowMs;
  if (!Number.isFinite(startMs)) return <time title="Elapsed time">—</time>;
  return <time title="Elapsed time">{formatElapsedTime(startMs, endMs)}</time>;
}

function JobCard({
  job,
  onAction,
  onDelete,
}: {
  job: StudioJob;
  onAction: (jobId: string, action: "cancel" | "resume") => void;
  onDelete: (jobId: string) => void;
}) {
  return (
    <article className={`studio-job job-${job.state}`}>
      <header>
        <span><i />{JOB_STATE_LABELS[job.state] ?? job.state.toUpperCase()}</span>
        <JobElapsedTime job={job} />
      </header>
      <div className="job-stage">
        <strong>{jobTitle(job)}</strong>
        {job.state !== "pending" && <b>{job.progress}%</b>}
      </div>
      {job.plan && job.plan.total > 1 && <small className="job-step">Step {job.plan.step} of {job.plan.total}</small>}
      <div className="job-progress" role="progressbar" aria-label={`${jobTitle(job)} progress`} aria-valuenow={job.progress} aria-valuemin={0} aria-valuemax={100}>
        <i style={{ width: `${job.progress}%` }} />
      </div>
      {job.state !== "pending" && <div className="job-pipeline" aria-label="Job stages">
        {job.estimated_stages.map((stage) => (
          <span
            key={stage}
            className={stage in job.stage_results ? "is-done" : stage === job.stage ? "is-current" : ""}
            title={stage}
          />
        ))}
      </div>}
      {jobDetailLabel(job) && !TERMINAL_JOB_STATES.has(job.state) && <p>{jobDetailLabel(job)}</p>}
      {job.error && <p className="studio-inline-error">{job.error}</p>}
      <footer>
        {!TERMINAL_JOB_STATES.has(job.state) && (
          <button type="button" onClick={() => onAction(job.job_id, "cancel")} disabled={job.cancel_requested}>
            {job.cancel_requested ? "CANCELLING…" : job.state === "pending" ? "REMOVE" : "CANCEL"}
          </button>
        )}
        {(job.state === "failed" || (job.state === "cancelled" && !job.plan?.held)) && (
          <button type="button" onClick={() => onAction(job.job_id, "resume")}>RESUME</button>
        )}
        {TERMINAL_JOB_STATES.has(job.state) && (
          <button type="button" className="delete-job" onClick={() => onDelete(job.job_id)}>DELETE</button>
        )}
      </footer>
    </article>
  );
}

export function JobCenter({
  jobs,
  onAction,
  onDelete,
}: {
  jobs: StudioJob[];
  onAction: (jobId: string, action: "cancel" | "resume") => void;
  onDelete: (jobId: string) => void;
}) {
  // Primero lo que está en marcha y después la cola, en el orden en que se hará.
  const activeJobs = jobs
    .filter((job) => !TERMINAL_JOB_STATES.has(job.state))
    .sort(
      (a, b) =>
        Number(a.state === "pending") - Number(b.state === "pending") ||
        (a.created_at ?? "").localeCompare(b.created_at ?? ""),
    );
  const previousJobs = jobs.filter((job) => TERMINAL_JOB_STATES.has(job.state));

  return (
    <>
      <header className="panel-heading">
        <div><strong>JOBS</strong></div>
        <small className={activeJobs.length ? "is-busy" : ""}>{activeJobs.length ? `${activeJobs.length} ACTIVE` : "IDLE"}</small>
      </header>
      <div className="jobs-summary-grid">
        <span><b>{jobs.length}</b>TOTAL</span>
        <span><b>{activeJobs.length}</b>ACTIVE</span>
        <span><b>{jobs.filter((job) => job.state === "failed").length}</b>FAILED</span>
      </div>
      <div className="jobs-list panel-scroll">
        {jobs.length === 0 && <div className="studio-empty compact">No jobs yet.</div>}
        {activeJobs.length > 0 && (
          <section className="jobs-active" aria-labelledby="active-jobs-title">
            <h3 id="active-jobs-title">In progress</h3>
            {activeJobs.map((job) => <JobCard key={job.job_id} job={job} onAction={onAction} onDelete={onDelete} />)}
          </section>
        )}
        {previousJobs.length > 0 && (
          <details className="jobs-previous" open={activeJobs.length === 0 ? true : undefined}>
            <summary className="jobs-previous-toggle">
              Previous <b>{previousJobs.length}</b><i aria-hidden="true">⌄</i>
            </summary>
            {previousJobs.map((job) => (
              <JobCard key={job.job_id} job={job} onAction={onAction} onDelete={onDelete} />
            ))}
          </details>
        )}
      </div>
    </>
  );
}

export function JobProgressCapsule({ job, onOpen }: { job: StudioJob | null; onOpen: () => void }) {
  if (!job) return null;
  return (
    <button type="button" className="job-progress-capsule" onClick={onOpen} aria-label={`Open jobs, ${job.progress}% complete`}>
      <span><i /><strong>{jobTitle(job)}</strong><small>{job.progress}%</small></span>
      <span className="job-capsule-progress"><i style={{ width: `${job.progress}%` }} /></span>
      <JobElapsedTime job={job} />
    </button>
  );
}
