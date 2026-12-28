import { API_URL, handleAuthenticationFailure } from "./api";

export interface MusicalEvent {
  id: string;
  key?: string;
  type: string;
  time_seconds: number;
  duration_seconds: number;
  measure: number | null;
  beat: number | null;
  pitch_midi?: number | null;
  velocity?: number | null;
  drum_class?: string | null;
  confidence?: Record<string, number> | null;
  notation?: Record<string, unknown> | null;
  tablature?: { string: number; fret: number; technique?: string | null } | null;
}

export const STRING_INSTRUMENTS = new Set(["bass", "guitar"]);

export interface ScoreVersion {
  id: string;
  revision: number;
  parent_id: string | null;
  created_by: string;
  parameters: Record<string, unknown>;
  job_id: string | null;
  n_events: number;
}

export interface Track {
  id: string;
  instrument: string;
  source_type: string;
  tuning: string[] | null;
  model_ref: string | null;
  versions: ScoreVersion[];
}

export interface EditOperation {
  op: "update" | "insert" | "delete";
  key?: string;
  fields?: Record<string, unknown>;
}

const NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"];

export function midiToName(midi: number | null | undefined): string {
  if (midi === null || midi === undefined) return "—";
  return `${NOTE_NAMES[midi % 12]}${Math.floor(midi / 12) - 1}`;
}

export function confidenceColor(v: number | null | undefined): string {
  if (v === null || v === undefined) return "var(--muted)";
  if (v >= 0.85) return "#1a9850";
  if (v >= 0.6) return "#e0a000";
  if (v >= 0.35) return "#f46d43";
  return "#d73027";
}

export function eventConfidence(e: MusicalEvent): number | null {
  if (!e.confidence) return null;
  const vals = Object.values(e.confidence).filter((x) => typeof x === "number");
  return vals.length ? Math.min(...vals) : null;
}

// Valores de nota estándar en pulsos de negra (para editar la duración, F2.8)
export const DURATION_OPTIONS: { label: string; beats: number }[] = [
  { label: "Whole note", beats: 4 },
  { label: "Dotted half note", beats: 3 },
  { label: "Half note", beats: 2 },
  { label: "Dotted quarter note", beats: 1.5 },
  { label: "Quarter note", beats: 1 },
  { label: "Dotted eighth note", beats: 0.75 },
  { label: "Eighth note", beats: 0.5 },
  { label: "Sixteenth note", beats: 0.25 },
];

export function closestDurationBeats(beats: number | undefined): number {
  if (beats === undefined) return 1;
  return DURATION_OPTIONS.reduce((best, o) =>
    Math.abs(o.beats - beats) < Math.abs(best.beats - beats) ? o : best,
  ).beats;
}

export async function fetchMusicXml(
  versionId: string,
  colorByConfidence: boolean,
  semitones = 0,
): Promise<string> {
  const res = await fetch(
    `${API_URL}/v1/score-versions/${versionId}/musicxml?color_by_confidence=${colorByConfidence}&semitones=${semitones}`,
    { credentials: "include" },
  );
  handleAuthenticationFailure(res, true);
  if (!res.ok) throw new Error(`Could not load the score (${res.status})`);
  return res.text();
}
