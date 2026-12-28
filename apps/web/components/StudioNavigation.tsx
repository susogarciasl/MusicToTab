"use client";

import type { StudioView } from "../lib/studio-view";

interface StudioNavigationProps {
  variant: "compact" | "mobile";
  activeView: StudioView;
  activeTrackView: "audio" | "midi";
  audioCount: number;
  midiCount: number;
  jobCount: number;
  failedJobCount?: number;
  onSelect: (view: StudioView) => void;
}

export function StudioNavigation({
  variant,
  activeView,
  activeTrackView,
  audioCount,
  midiCount,
  jobCount,
  failedJobCount = 0,
  onSelect,
}: StudioNavigationProps) {
  const tracksView = activeView === "audio" || activeView === "midi";
  const trackCount = activeTrackView === "audio" ? audioCount : midiCount;

  return (
    <nav className={`studio-navigation studio-navigation-${variant}`} aria-label="Studio views">
      <button
        type="button"
        aria-controls="studio-prepare-panel"
        className={activeView === "prepare" ? "is-active" : ""}
        aria-current={activeView === "prepare" ? "page" : undefined}
        onClick={() => onSelect("prepare")}
      >
        <i aria-hidden="true">⌁</i>
        <span>Song</span>
      </button>
      <button
        type="button"
        aria-controls="studio-tracks-panel"
        className={tracksView ? "is-active" : ""}
        aria-current={tracksView ? "page" : undefined}
        onClick={() => onSelect(activeTrackView)}
      >
        <i aria-hidden="true">▥</i>
        <span>Tracks</span>
        <b aria-label={`${trackCount} tracks`}>{trackCount}</b>
      </button>
      <button
        type="button"
        aria-controls="studio-jobs-panel"
        className={activeView === "jobs" ? "is-active" : ""}
        aria-current={activeView === "jobs" ? "page" : undefined}
        onClick={() => onSelect("jobs")}
      >
        <i aria-hidden="true">◷</i>
        <span>Jobs</span>
        <b className={jobCount > 0 ? "is-busy" : failedJobCount > 0 ? "is-failed" : ""} aria-label={`${jobCount} active jobs and ${failedJobCount} failed jobs`}>
          {jobCount || failedJobCount}
        </b>
      </button>
    </nav>
  );
}
