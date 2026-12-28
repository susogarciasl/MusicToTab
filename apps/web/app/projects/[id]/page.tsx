"use client";

import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import { useAppDialog } from "../../../components/AppDialog";
import { ARRANGEMENT_DEFAULTS, type ArrangementOptions } from "../../../components/ArrangementPanel";
import AudioStemMixer, {
  type AudioMixerTrack,
  type TrackTranscriptionBackend,
} from "../../../components/AudioStemMixer";
import {
  JobCenter,
  JobProgressCapsule,
  TERMINAL_JOB_STATES,
  jobTitle,
  type StudioJob,
} from "../../../components/JobCenter";
import MidiStudioPlayer from "../../../components/MidiStudioPlayer";
import type { AskRendition } from "../../../lib/song-audio";
import { useWaveforms } from "../../../lib/waveforms";
import PlayAlong, { type PlayAlongScore } from "../../../components/PlayAlong";
import { ProjectStudioShell } from "../../../components/ProjectStudioShell";
import RequestDialog, { type PreviousVersion } from "../../../components/RequestDialog";
import type { PlayerTrackOption } from "../../../components/SelectableTrackPlayer";
import SongPanel, { type SongScore } from "../../../components/SongPanel";
import StudioActions, { type SongStage } from "../../../components/StudioActions";
import { StudioNavigation } from "../../../components/StudioNavigation";
import { API_URL, AUTH_DISABLED, apiFetch } from "../../../lib/api";
import { useNetworkStatus } from "../../../lib/network-status";
import { useStudioLayout, useStudioView } from "../../../lib/studio-view";
import type { Goal, RequestSeed, WantBody } from "../../../lib/want";

interface Project {
  id: string;
  title: string;
  settings: Record<string, unknown>;
}
interface Asset {
  id: string;
  kind: string;
  status: string;
  original_filename: string | null;
  stem_name: string | null;
  duration_seconds: number | null;
  parent_asset_id: string | null;
  download_url: string | null;
  meta: Record<string, unknown>;
}
interface ScoreVersion {
  id: string;
  revision: number;
  n_events: number;
  parameters: Record<string, unknown>;
  created_at: string | null;
}
interface Track {
  id: string;
  source_instrument?: string | null;
  instrument: string;
  display_name?: string | null;
  source_type: string;
  model_ref: string | null;
  tuning: string[] | null;
  versions: ScoreVersion[];
  /** Versión para piano hecha con unas notas que ya se han cambiado. */
  outdated?: boolean;
}
interface CapabilityProfile {
  available: boolean;
  reason?: string | null;
  separation?: {
    model?: string;
    version?: string;
    device?: { type?: string };
    stems?: string[];
  };
}
interface Capabilities {
  policy: { strict_default: boolean; fallback_requires_opt_in: boolean };
  profiles: { fast: CapabilityProfile; quality: CapabilityProfile };
  transcription_engines?: {
    muscriptor: {
      available: boolean;
      configured: boolean;
      reason?: string | null;
      model: string;
      device: string;
    };
  };
}

const STEM_ORDER = [
  "vocals",
  "piano",
  "bass",
  "drums",
  "guitar",
  "lead_guitar",
  "rhythm_guitar",
  "other",
] as const;
const STEM_LABELS: Record<(typeof STEM_ORDER)[number], string> = {
  vocals: "Vocals",
  piano: "Piano",
  bass: "Bass",
  drums: "Drums",
  guitar: "Guitar",
  lead_guitar: "Lead guitar",
  rhythm_guitar: "Rhythm guitar",
  other: "Other",
};

const INSTRUMENT_LABELS: Record<string, string> = {
  piano: "Piano",
  acoustic_piano: "Acoustic piano",
  electric_piano: "Electric piano",
  guitar: "Guitar",
  acoustic_guitar: "Acoustic guitar",
  clean_electric_guitar: "Clean electric guitar",
  distorted_electric_guitar: "Distorted electric guitar",
  bass: "Bass",
  acoustic_bass: "Acoustic bass",
  electric_bass: "Electric bass",
  drums: "Drums",
  voice: "Voice",
  string_ensemble: "String ensemble",
  synth_strings: "Synth strings",
  brass_section: "Brass section",
  flutes: "Flutes",
};

function instrumentLabel(instrument: string): string {
  return (
    INSTRUMENT_LABELS[instrument] ??
    instrument
      .split("_")
      .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
      .join(" ")
  );
}

type TrackTab = "audio" | "transcriptions";

function computeDeviceLabel(device?: string | null) {
  if (device?.toLowerCase() === "cuda") return "GPU · CUDA";
  if (device?.toLowerCase() === "auto") return "GPU/CPU · AUTO";
  return "CPU";
}

export default function ProjectPage() {
  const params = useParams<{ id: string }>();
  const router = useRouter();
  const projectId = params.id;
  const [project, setProject] = useState<Project | null>(null);
  const [assets, setAssets] = useState<Asset[]>([]);
  const [jobs, setJobs] = useState<StudioJob[]>([]);
  const [tracks, setTracks] = useState<Track[]>([]);
  const [capabilities, setCapabilities] = useState<Capabilities | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [activeTab, setActiveTab] = useState<TrackTab>("audio");
  const [mountedTabs, setMountedTabs] = useState<Set<TrackTab>>(() => new Set(["audio"]));
  const [opened, setOpened] = useState<{ versionId: string; times: number } | null>(null);
  const [request, setRequest] = useState<RequestSeed | null>(null);
  const [playing, setPlaying] = useState<PlayAlongScore | null>(null);
  const [mixerMix, setMixerMix] = useState<Map<string, number>>(new Map());
  const [playMix, setPlayMix] = useState<Map<string, number> | null>(null);
  const waveforms = useWaveforms(
    projectId,
    assets.filter((asset) => asset.kind === "original" || asset.kind === "stem").map((asset) => asset.id),
  );
  const [finished, setFinished] = useState<{ job: StudioJob } | null>(null);
  const mixKey = useRef("");
  const knownStates = useRef<Map<string, string>>(new Map());
  const sources = useRef<Map<string, EventSource>>(new Map());
  const reconnectTimers = useRef<Map<string, number>>(new Map());
  const watchJobRef = useRef<(jobId: string) => void>(() => undefined);
  const { askConfirmation, requestText, dialog } = useAppDialog();
  const { studioView, selectStudioView } = useStudioView();
  const studioLayout = useStudioLayout();
  const { online, reconnected } = useNetworkStatus();

  useEffect(() => {
    if (studioView === "audio") setActiveTab("audio");
    if (studioView === "midi") setActiveTab("transcriptions");
  }, [studioView]);

  useEffect(() => {
    setMountedTabs((current) => {
      if (current.has(activeTab)) return current;
      const next = new Set(current);
      next.add(activeTab);
      return next;
    });
  }, [activeTab]);

  function selectTrackTab(tab: TrackTab) {
    setActiveTab(tab);
    selectStudioView(tab === "audio" ? "audio" : "midi");
  }

  // Recién subida, la canción pregunta qué se quiere hacer con ella.
  useEffect(() => {
    const url = new URL(window.location.href);
    if (!url.searchParams.has("want")) return;
    url.searchParams.delete("want");
    window.history.replaceState(window.history.state, "", url);
    setRequest({ mode: "want", firstTime: true });
  }, []);

  const freshAudioUrl = useCallback(
    async (id: string) => {
      const latest = await apiFetch<Asset[]>(`/v1/projects/${projectId}/assets`, {}, true);
      return latest.find((asset) => asset.id === id)?.download_url ?? null;
    },
    [projectId],
  );
  /** De tres en tres, que es lo que hace a la vez el servidor. */
  const renditionQueue = useRef<Promise<unknown>[]>([Promise.resolve(), Promise.resolve(), Promise.resolve()]);
  const askRendition = useCallback<AskRendition>(
    (id, { semitones, tempo }, stillWanted) => {
      const lane = renditionQueue.current.shift()!;
      const answer = lane.then(() => {
        if (!stillWanted()) throw new Error("No longer needed");
        return apiFetch<{ download_url: string }>(
          `/v1/projects/${projectId}/assets/${id}/renditions`,
          { method: "POST", body: JSON.stringify({ semitones, tempo_percent: tempo }) },
          true,
        );
      });
      renditionQueue.current.push(answer.catch(() => undefined));
      return answer.then((body) => body.download_url);
    },
    [projectId],
  );
  /** Al abrir la partitura se sigue a la velocidad a la que se estaba tocando. */
  const tempoRef = useRef(100);
  const rememberTempo = useCallback((tempo: number) => {
    tempoRef.current = tempo;
  }, []);
  /** La mezcla del mezclador es la que se oye al tocar, hasta que se elija otra allí. */
  const rememberMix = useCallback((mix: Map<string, number>) => {
    const key = JSON.stringify([...mix]);
    if (mixKey.current === key) return;
    mixKey.current = key;
    setMixerMix(mix);
    setPlayMix(null);
  }, []);

  const drawerOpen = studioView === "prepare" || studioView === "jobs";

  useEffect(() => {
    if (studioLayout === "wide" || !drawerOpen || request || playing) return;
    const handleEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        selectStudioView(activeTab === "audio" ? "audio" : "midi");
      }
    };
    window.addEventListener("keydown", handleEscape);
    return () => window.removeEventListener("keydown", handleEscape);
  }, [activeTab, drawerOpen, playing, request, selectStudioView, studioLayout]);

  const reload = useCallback(async () => {
    const [a, j, t] = await Promise.all([
      apiFetch<Asset[]>(`/v1/projects/${projectId}/assets`, {}, true),
      apiFetch<StudioJob[]>(`/v1/projects/${projectId}/jobs`, {}, true),
      apiFetch<Track[]>(`/v1/projects/${projectId}/tracks`, {}, true),
    ]);
    setAssets(a);
    setJobs(j);
    setTracks(t);
  }, [projectId]);

  const watchJob = useCallback(
    (jobId: string) => {
      if (sources.current.has(jobId)) return;
      const pendingReconnect = reconnectTimers.current.get(jobId);
      if (pendingReconnect !== undefined) {
        window.clearTimeout(pendingReconnect);
        reconnectTimers.current.delete(jobId);
      }
      let finished = false;
      const es = new EventSource(`${API_URL}/v1/jobs/${jobId}/events`, {
        withCredentials: true,
      });
      es.addEventListener("progress", (ev) => {
        const job = JSON.parse((ev as MessageEvent).data) as StudioJob;
        setJobs((prev) => prev.map((j) => (j.job_id === job.job_id ? job : j)));
        if (TERMINAL_JOB_STATES.has(job.state)) {
          finished = true;
          es.close();
          sources.current.delete(jobId);
          reload().catch(() => undefined);
        }
      });
      es.onerror = () => {
        es.close();
        sources.current.delete(jobId);
        if (finished || reconnectTimers.current.has(jobId)) return;
        const timer = window.setTimeout(() => {
          reconnectTimers.current.delete(jobId);
          if (!navigator.onLine) return;
          reload()
            .catch(() => undefined)
            .finally(() => watchJobRef.current(jobId));
        }, 2500);
        reconnectTimers.current.set(jobId, timer);
      };
      sources.current.set(jobId, es);
    },
    [reload],
  );
  watchJobRef.current = watchJob;

  useEffect(() => {
    apiFetch<Project>(`/v1/projects/${projectId}`, {}, true)
      .then((p) => {
        setProject(p);
        return reload();
      })
      .catch((err) => {
        setError(err instanceof Error ? err.message : "Error");
        if (!AUTH_DISABLED) router.replace("/login");
      });
    apiFetch<Capabilities>("/v1/system/capabilities")
      .then(setCapabilities)
      .catch(() => undefined);
    const current = sources.current;
    const timers = reconnectTimers.current;
    return () => {
      current.forEach((es) => es.close());
      current.clear();
      timers.forEach((timer) => window.clearTimeout(timer));
      timers.clear();
    };
  }, [projectId, router, reload]);

  useEffect(() => {
    if (!online) return;
    jobs
      .filter((j) => !TERMINAL_JOB_STATES.has(j.state) && j.state !== "pending")
      .forEach((j) => watchJob(j.job_id));
  }, [jobs, online, watchJob]);

  // Los pasos en espera arrancan solos en el servidor: se mira de vez en cuando si ya han salido.
  const waiting = jobs.some((job) => job.state === "pending");
  useEffect(() => {
    if (!waiting || !online) return;
    const timer = window.setInterval(() => void reload().catch(() => undefined), 2500);
    return () => window.clearInterval(timer);
  }, [online, reload, waiting]);

  // Al acabar lo pedido se avisa, sin sacar a nadie de donde esté.
  useEffect(() => {
    for (const job of jobs) {
      const before = knownStates.current.get(job.job_id);
      knownStates.current.set(job.job_id, job.state);
      const last = !job.plan || job.plan.step === job.plan.total;
      if (before && !TERMINAL_JOB_STATES.has(before) && job.state === "completed" && last) {
        setFinished({ job });
      }
    }
  }, [jobs]);

  function openVersion(versionId: string) {
    setOpened((current) => ({ versionId, times: (current?.times ?? 0) + 1 }));
    selectTrackTab("transcriptions");
  }

  function openResult(goal: Goal) {
    setRequest(null);
    setFinished(null);
    if (goal === "stems") selectTrackTab("audio");
    else selectTrackTab("transcriptions");
  }

  function requested(started: StudioJob[]) {
    setRequest(null);
    setFinished(null);
    setJobs((previous) => [...started, ...previous]);
    void reload().catch(() => undefined);
  }

  /** Pone al día una versión para piano con las notas de ahora y sus mismas opciones. */
  async function updateVersion(trackId: string, options: ArrangementOptions) {
    setError(null);
    const body: WantBody = { goal: "piano", track_id: trackId, arrangement: options };
    try {
      const { jobs: started } = await apiFetch<{ jobs: StudioJob[] }>(
        `/v1/projects/${projectId}/requests`,
        { method: "POST", body: JSON.stringify(body) },
        true,
      );
      requested(started);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not update the piano version");
    }
  }

  async function restoreVersion(version: PreviousVersion) {
    setError(null);
    try {
      await apiFetch(`/v1/score-versions/${version.versionId}/restore`, { method: "POST" }, true);
      await reload();
      setRequest(null);
    } catch (err) {
      setRequest(null);
      setError(err instanceof Error ? err.message : "Could not go back to that version");
    }
  }

  function transcribeTrack(track: AudioMixerTrack, backend: TrackTranscriptionBackend) {
    setRequest({ mode: "want", goal: "notes", source: track.stemName ?? "mix", backend });
  }

  async function jobAction(jobId: string, action: "cancel" | "resume") {
    try {
      const job = await apiFetch<StudioJob>(`/v1/jobs/${jobId}/${action}`, { method: "POST" }, true);
      setJobs((prev) => prev.map((j) => (j.job_id === job.job_id ? job : j)));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Unexpected error");
    }
  }

  async function deleteJob(jobId: string) {
    const confirmed = await askConfirmation({
      title: "DELETE JOB",
      message: "The job will be removed from history. Generated scores will be kept.",
      confirmLabel: "Delete job",
      tone: "danger",
    });
    if (!confirmed) return;
    try {
      await apiFetch(`/v1/jobs/${jobId}`, { method: "DELETE" }, true);
      setJobs((prev) => prev.filter((j) => j.job_id !== jobId));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Unexpected error");
    }
  }

  async function renameTrack(track: PlayerTrackOption) {
    const next = await requestText({
      title: "RENAME TRACK",
      message: "This changes only the visible track name, not its detected musical identity.",
      inputLabel: "TRACK NAME",
      initialValue: track.label,
      confirmLabel: "Save",
    });
    if (!next || next === track.label) return;
    try {
      await apiFetch(
        `/v1/tracks/${track.trackId}`,
        { method: "PATCH", body: JSON.stringify({ display_name: next }) },
        true,
      );
      await reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not rename the track");
    }
  }

  async function assignTrackInstrument(track: PlayerTrackOption, instrument: string) {
    if (instrument === track.instrument) return;
    try {
      await apiFetch(
        `/v1/tracks/${track.trackId}`,
        { method: "PATCH", body: JSON.stringify({ instrument }) },
        true,
      );
      await reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not change the assigned instrument");
    }
  }

  async function deleteTrack(track: PlayerTrackOption) {
    const confirmed = await askConfirmation({
      title: "DELETE TRACK",
      message: `“${track.label}” and its MIDI, score, and exports will be permanently deleted.`,
      confirmLabel: "Delete track",
      tone: "danger",
    });
    if (!confirmed) return;
    try {
      await apiFetch(`/v1/tracks/${track.trackId}`, { method: "DELETE" }, true);
      await reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not delete the track");
    }
  }

  async function renameProject() {
    if (!project) return;
    const next = await requestText({
      title: "RENAME PROJECT",
      message: "The audio and generated tracks will remain linked to this project.",
      inputLabel: "NEW NAME",
      initialValue: project.title,
      confirmLabel: "Save",
    });
    if (!next || next === project.title) return;
    try {
      const updated = await apiFetch<Project>(
        `/v1/projects/${projectId}`,
        { method: "PATCH", body: JSON.stringify({ title: next }) },
        true,
      );
      setProject(updated);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Unexpected error");
    }
  }

  async function deleteProject() {
    if (!project) return;
    const confirmed = await askConfirmation({
      title: "DELETE PROJECT",
      message: `“${project.title}”, its audio, and all generated tracks will be deleted.`,
      confirmLabel: "Delete project",
      tone: "danger",
    });
    if (!confirmed) return;
    try {
      await apiFetch(`/v1/projects/${projectId}`, { method: "DELETE" }, true);
      router.replace("/projects");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Unexpected error");
    }
  }

  async function setAnalyticsConsent(enabled: boolean) {
    try {
      const updated = await apiFetch<Project>(
        `/v1/projects/${projectId}`,
        { method: "PATCH", body: JSON.stringify({ settings: { analytics_consent: enabled } }) },
        true,
      );
      setProject(updated);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not update anonymous metrics");
    }
  }

  if (error && !project) return <p className="error">{error}</p>;
  if (!project) return <p>Loading…</p>;

  const originals = assets.filter((a) => a.kind === "original");
  const stems = assets.filter((a) => a.kind === "stem");
  const configuredAudioId =
    typeof project.settings.fixed_audio_asset_id === "string"
      ? project.settings.fixed_audio_asset_id
      : null;
  const projectAudio =
    originals.find((asset) => asset.id === configuredAudioId) ?? originals.at(0);
  const activeJobs = jobs.filter((job) => !TERMINAL_JOB_STATES.has(job.state));
  const failedJobs = jobs.filter((job) => job.state === "failed");

  const muscriptorCapability = capabilities?.transcription_engines?.muscriptor;
  const configuredComputeDevice = muscriptorCapability?.device ?? "cpu";
  const gpuRuntime = configuredComputeDevice.toLowerCase() === "cuda";
  const configuredComputeLabel = computeDeviceLabel(configuredComputeDevice);
  const normalizedAudioIds = new Set(
    assets
      .filter(
        (asset) => asset.kind === "normalized" && asset.parent_asset_id === projectAudio?.id,
      )
      .map((asset) => asset.id),
  );
  const separationParents = new Set([
    ...(projectAudio ? [projectAudio.id] : []),
    ...normalizedAudioIds,
  ]);
  const latestAudioStems = new Map<string, Asset>();
  stems
    .filter(
      (stem) =>
        (stem.meta.transcription_engine === "separation" ||
          stem.meta.model === "bs_roformer_sw_6s") &&
        stem.parent_asset_id !== null &&
        separationParents.has(stem.parent_asset_id),
    )
    .forEach((stem) => {
      if (stem.stem_name) latestAudioStems.set(stem.stem_name, stem);
    });
  const guitarStem = latestAudioStems.get("guitar");
  if (guitarStem) {
    stems
      .filter(
        (stem) =>
          stem.parent_asset_id === guitarStem.id &&
          stem.meta.model === "mel_band_roformer_lead_rhythm_guitar_listra92" &&
          (stem.stem_name === "lead_guitar" || stem.stem_name === "rhythm_guitar"),
      )
      .forEach((stem) => latestAudioStems.set(stem.stem_name!, stem));
  }
  const latestMidiByInstrument = new Map<string, PlayerTrackOption>();
  tracks.forEach((track) => {
    const isArrangement = track.source_type === "arrangement";
    if (!isArrangement && !track.source_type.startsWith("transcription")) return;
    const latestVersion = track.versions.at(-1);
    if (!latestVersion) return;
    latestMidiByInstrument.set(track.id, {
      trackId: track.id,
      versionId: latestVersion.id,
      instrument: track.instrument,
      sourceInstrument: track.source_instrument,
      label: track.display_name?.trim() || instrumentLabel(track.instrument),
      revision: latestVersion.revision,
      nEvents: latestVersion.n_events,
      isArrangement,
    });
  });
  const playerTracks = [...latestMidiByInstrument.values()];
  const currentMeters = [
    ...new Set(
      tracks
        .filter((track) => track.source_type.startsWith("transcription"))
        .map((track) => track.versions.at(-1)?.parameters)
        .filter((params) => params?.numerator && params?.denominator)
        .map((params) => `${params?.numerator}/${params?.denominator}`),
    ),
  ];
  const hasTranscribed = (family: string) =>
    playerTracks.some(
      (track) =>
        !track.isArrangement && (track.sourceInstrument ?? track.instrument).includes(family),
    );

  const stemColors: Record<string, string> = {
    vocals: "#f973a9",
    piano: "#44d7b6",
    bass: "#8b7cff",
    drums: "#ffb454",
    guitar: "#4db8ff",
    lead_guitar: "#44d7b6",
    rhythm_guitar: "#8b7cff",
    other: "#aab5c8",
  };
  const hasDerivedGuitars =
    latestAudioStems.has("lead_guitar") && latestAudioStems.has("rhythm_guitar");
  const audioMixerTracks: AudioMixerTrack[] = [
    ...(projectAudio?.download_url
      ? [
          {
            id: projectAudio.id,
            label: projectAudio.original_filename ?? "Original mix",
            url: projectAudio.download_url,
            color: "#ffcf5a",
            kind: "mix" as const,
            defaultSelected: latestAudioStems.size === 0,
          },
        ]
      : []),
    ...STEM_ORDER.flatMap((name) => {
      // Once the specialized split is complete, Lead guitar and Rhythm guitar
      // replace the aggregate Guitar stem in the mixer. The parent asset stays
      // stored internally so it can retain the split provenance.
      if (name === "guitar" && hasDerivedGuitars) return [];
      const stem = latestAudioStems.get(name);
      return stem?.download_url
        ? [
            {
              id: stem.id,
              label: STEM_LABELS[name],
              url: stem.download_url,
              color: stemColors[name],
              kind: "stem" as const,
              stemName: name,
              defaultSelected: true,
              mp3ExportUrl: `/v1/projects/${projectId}/assets/${stem.id}/exports/mp3`,
              canSplitGuitars: name === "guitar",
            },
          ]
        : [];
    }),
  ];
  const optionsOf = (track: Track): ArrangementOptions | null => {
    const saved = track.versions.at(-1)?.parameters.arrangement;
    return saved ? { ...ARRANGEMENT_DEFAULTS, ...(saved as Partial<ArrangementOptions>) } : null;
  };
  const trackById = new Map(tracks.map((track) => [track.id, track]));
  const songScores: (SongScore & { isArrangement: boolean })[] = playerTracks.map((track) => ({
    trackId: track.trackId,
    versionId: track.versionId,
    label: track.label,
    outdated: trackById.get(track.trackId)?.outdated === true,
    canPlay: Boolean(projectAudio?.download_url),
    isArrangement: track.isArrangement === true,
  }));
  const pianoVersions = songScores.filter((score) => score.isArrangement);
  const instrumentScores = songScores.filter((score) => !score.isArrangement);
  const previousVersions: PreviousVersion[] = playerTracks.flatMap((track) => {
    const version = trackById.get(track.trackId)?.versions.at(-2);
    return version
      ? [{ trackId: track.trackId, label: track.label, versionId: version.id, createdAt: version.created_at }]
      : [];
  });
  const working = (...kinds: string[]) => activeJobs.some((job) => kinds.includes(job.kind));
  const stage = (
    id: string,
    label: string,
    done: boolean,
    busyNow: boolean,
    goal: Goal,
  ): SongStage => ({
    id,
    label,
    state: busyNow ? "working" : done ? "done" : "missing",
    onSelect: () => (done ? openResult(goal) : setRequest({ mode: "want", goal })),
  });
  const stages = [
    stage("stems", "Tracks", latestAudioStems.size > 0, working("separation", "guitar_separation"), "stems"),
    stage("notes", "Notes", instrumentScores.length > 0, working("transcription", "renotation"), "notes"),
    stage("piano", "Piano", pianoVersions.length > 0, working("arrangement"), "piano"),
  ];
  const playable = (track: AudioMixerTrack) => ({
    id: track.id,
    label: track.label,
    url: track.url,
    color: track.color,
    kind: track.kind,
  });
  const currentMix = playMix ?? mixerMix;
  const finishedGoal: Goal | null = !finished
    ? null
    : finished.job.kind === "arrangement"
      ? "piano"
      : finished.job.kind.endsWith("separation")
        ? "stems"
        : "notes";

  function openFinished() {
    const written = finished?.job.stage_results.arrange as { score_version_id?: string } | undefined;
    if (written?.score_version_id) {
      openVersion(written.score_version_id);
      setFinished(null);
    } else if (finishedGoal) openResult(finishedGoal);
  }

  const sourcePanelInert =
    studioLayout === "single"
      ? studioView !== "prepare"
      : studioLayout === "drawer"
        ? studioView !== "prepare"
        : studioLayout === "split"
          ? studioView === "jobs"
          : false;
  const tracksPanelInert =
    studioLayout === "single"
      ? studioView !== "audio" && studioView !== "midi"
      : studioLayout === "drawer"
        ? studioView === "prepare" || studioView === "jobs"
        : studioLayout === "split"
          ? studioView === "jobs"
          : false;
  const jobsPanelInert = studioLayout !== "wide" && studioView !== "jobs";

  return (
    <ProjectStudioShell view={studioView}>
      <div className="studio-top">
      <header className="studio-project-header">
        <div className="studio-title-group">
          <Link href="/projects" aria-label="Back to projects">‹</Link>
          <div>
                        <h1>{project.title}</h1>
          </div>
        </div>
        <StudioNavigation
          variant="compact"
          activeView={studioView}
          activeTrackView={activeTab === "audio" ? "audio" : "midi"}
          audioCount={audioMixerTracks.length}
          midiCount={playerTracks.length}
          jobCount={activeJobs.length}
          failedJobCount={failedJobs.length}
          onSelect={selectStudioView}
        />
        <div className="studio-header-status">
          <span className="status-chip"><i className={online ? "online" : "offline"} /> {online ? "ONLINE" : "OFFLINE"}</span>
          <details className="studio-menu">
            <summary>Project ▾</summary>
            <div>
              <div className="studio-menu-system">
                <span>SYSTEM INFORMATION</span>
                <strong>{gpuRuntime ? "GPU RUNTIME" : "LOCAL"}</strong>
                <small>{gpuRuntime ? configuredComputeLabel : "CPU · MULTICORE"}</small>
              </div>
              <button type="button" onClick={renameProject}>Rename</button>
              <label>
                <input
                  type="checkbox"
                  checked={project.settings.analytics_consent === true}
                  onChange={(event) => setAnalyticsConsent(event.target.checked)}
                />
                Anonymous metrics
              </label>
              <button type="button" className="danger" onClick={deleteProject}>Delete project</button>
            </div>
          </details>
        </div>
      </header>
      {projectAudio && <StudioActions stages={stages} onRequest={setRequest} />}
      </div>

      {(!online || reconnected || error || busy) && (
        <div
          className={`studio-notice ${error ? "is-error" : !online ? "is-offline" : reconnected ? "is-reconnected" : ""}`}
          role={error ? "alert" : "status"}
          aria-live="polite"
        >
          <i /> {!online ? "Offline. Jobs and controls will recover when the connection returns." : reconnected ? "Connection restored. Synchronizing jobs…" : error ?? busy}
          {error && <button type="button" onClick={() => setError(null)}>×</button>}
        </div>
      )}
      {online && !reconnected && !error && !busy && finished && (
        <div className="studio-notice is-finished" role="status">
          <i /> Ready: {jobTitle(finished.job)}
          <button type="button" className="studio-notice-open" onClick={openFinished}>Open</button>
          <button type="button" aria-label="Dismiss" onClick={() => setFinished(null)}>×</button>
        </div>
      )}

      <div className="studio-workspace">
        <button
          type="button"
          className="studio-drawer-scrim"
          aria-label="Close panel"
          onClick={() => selectStudioView(activeTab === "audio" ? "audio" : "midi")}
        />
        <aside
          id="studio-prepare-panel"
          className="studio-panel studio-source-panel"
          aria-label="Song"
          aria-hidden={sourcePanelInert || undefined}
          inert={sourcePanelInert || undefined}
        >
          <header className="panel-heading">
            <div><strong>THIS SONG</strong></div>
          </header>
          <div className="panel-scroll">
            {projectAudio ? (
              <SongPanel
                filename={projectAudio.original_filename}
                duration={projectAudio.duration_seconds}
                pianoVersions={pianoVersions}
                instruments={instrumentScores}
                audioTracks={audioMixerTracks.filter((track) => track.kind === "stem").map((track) => track.label)}
                onRequest={setRequest}
                onOpen={(score) => openVersion(score.versionId)}
                onPlayAlong={setPlaying}
                onUpdate={(score) =>
                  void updateVersion(
                    score.trackId,
                    optionsOf(trackById.get(score.trackId)!) ?? ARRANGEMENT_DEFAULTS,
                  )
                }
                onOpenMixer={() => selectTrackTab("audio")}
              />
            ) : (
              <div className="studio-empty compact">
                This legacy project has no audio. Delete it and create a new one, selecting the
                file during project creation.
              </div>
            )}
          </div>
        </aside>

        <main
          id="studio-tracks-panel"
          className="studio-panel studio-tracks-panel"
          aria-label="Tracks"
          aria-hidden={tracksPanelInert || undefined}
          inert={tracksPanelInert || undefined}
        >
          <header className="tracks-header">
            <div className="studio-tabs">
              <button type="button" className={activeTab === "audio" ? "is-active" : ""} onClick={() => selectTrackTab("audio")}>
                AUDIO TRACKS <b>{audioMixerTracks.length}</b>
              </button>
              <button type="button" className={activeTab === "transcriptions" ? "is-active" : ""} onClick={() => selectTrackTab("transcriptions")}>
                 SCORES <b>{playerTracks.length}</b>
              </button>
            </div>
          </header>
          <div className="tracks-body">
            <div className="studio-track-view" hidden={activeTab !== "audio"}>
              <AudioStemMixer
                  key={`audio-workspace-${audioMixerTracks.map((track) => track.id).join("-")}`}
                  tracks={audioMixerTracks}
                  waveforms={waveforms}
                  duration={projectAudio?.duration_seconds}
                  freshUrl={freshAudioUrl}
                  askRendition={askRendition}
                  mixExportUrl={`/v1/projects/${projectId}/exports/audio-mix/mp3`}
                  silenced={playing !== null}
                  onMixChange={rememberMix}
                  onSelectTranscription={transcribeTrack}
                  onSplitGuitars={() => setRequest({ mode: "want", goal: "stems", splitGuitars: true })}
                />
            </div>
            {mountedTabs.has("transcriptions") && (
              <div className="studio-track-view" hidden={activeTab !== "transcriptions"}>
                <MidiStudioPlayer
                  key={`midi-${opened?.times ?? 0}-${playerTracks.map((track) => `${track.versionId}:${track.instrument}:${track.label}`).join("-")}`}
                  tracks={playerTracks}
                  initialVersionId={opened?.versionId}
                  silenced={playing !== null}
                  recordings={audioMixerTracks.map(playable)}
                  recordingDuration={projectAudio?.duration_seconds}
                  waveforms={waveforms}
                  freshUrl={freshAudioUrl}
                  askRendition={askRendition}
                  onTempoChange={rememberTempo}
                  onPlayAlong={
                    projectAudio?.download_url
                      ? (track, semitones) => setPlaying({ versionId: track.versionId, label: track.label, semitones })
                      : undefined
                  }
                  onChangeVersion={(track) => setRequest({ mode: "change", goal: "piano", trackId: track.trackId })}
                  onMakePiano={() => setRequest({ mode: "want", goal: "piano" })}
                  onRenameTrack={renameTrack}
                  onAssignInstrument={assignTrackInstrument}
                  onDeleteTrack={deleteTrack}
                />
              </div>
            )}
          </div>
        </main>

        <aside
          id="studio-jobs-panel"
          className="studio-panel studio-jobs-panel"
          aria-label="Jobs"
          aria-hidden={jobsPanelInert || undefined}
          inert={jobsPanelInert || undefined}
        >
          <JobCenter jobs={jobs} onAction={jobAction} onDelete={deleteJob} />
        </aside>
      </div>

      <JobProgressCapsule job={activeJobs.find((job) => job.state !== "pending") ?? activeJobs[0] ?? null} onOpen={() => selectStudioView("jobs")} />

      <StudioNavigation
        variant="mobile"
        activeView={studioView}
        activeTrackView={activeTab === "audio" ? "audio" : "midi"}
        audioCount={audioMixerTracks.length}
        midiCount={playerTracks.length}
        jobCount={activeJobs.length}
        failedJobCount={failedJobs.length}
        onSelect={selectStudioView}
      />

      <footer className="studio-statusbar">
        <span>{audioMixerTracks.length} AUDIO TRACKS</span>
        <span>{playerTracks.length} SCORES</span>
        <span className="push">v0.4</span>
      </footer>
      {request && (
        <RequestDialog
          key={`${request.mode}-${request.goal ?? ""}-${request.trackId ?? ""}`}
          projectId={projectId}
          seed={request}
          stems={new Set(latestAudioStems.keys())}
          hasNotes={instrumentScores.length > 0}
          hasPiano={hasTranscribed("piano")}
          hasGuitar={hasTranscribed("guitar")}
          meters={currentMeters}
          pianoVersions={pianoVersions.map((score) => ({
            trackId: score.trackId,
            label: score.label,
            options: optionsOf(trackById.get(score.trackId)!),
          }))}
          previousVersions={previousVersions}
          onRequested={requested}
          onRestore={restoreVersion}
          onOpenResult={openResult}
          onSwitch={setRequest}
          onClose={() => setRequest(null)}
        />
      )}
      {playing && projectAudio && (
        <PlayAlong
          score={playing}
          instrument={playerTracks.find((track) => track.versionId === playing.versionId)?.instrument}
          tracks={audioMixerTracks.map(playable)}
          duration={projectAudio.duration_seconds ?? undefined}
          mix={currentMix}
          waveforms={waveforms}
          onMixChange={setPlayMix}
          freshUrl={freshAudioUrl}
          askRendition={askRendition}
          initialTempo={tempoRef.current}
          onTempoChange={rememberTempo}
          onSeparate={
            latestAudioStems.size === 0
              ? () => { setPlaying(null); setRequest({ mode: "want", goal: "stems" }); }
              : undefined
          }
          onClose={() => setPlaying(null)}
        />
      )}
      {dialog}
    </ProjectStudioShell>
  );
}
