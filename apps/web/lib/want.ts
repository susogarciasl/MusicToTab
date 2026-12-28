import type { ArrangementOptions } from "../components/ArrangementPanel";

export type Goal = "piano" | "notes" | "stems" | "meter";

/** Lo que se le pide a la API: un resultado. Los pasos los calcula ella. */
export interface WantBody {
  goal: Goal;
  source?: string;
  backend?: "muscriptor" | "high_resolution_piano";
  meter?: string;
  split_guitars?: boolean;
  arrangement?: ArrangementOptions;
  track_id?: string;
  use_vocals?: boolean;
  redo?: boolean;
}

export interface PlanStep {
  kind: string;
  label: string;
  status: "done" | "queued" | "todo";
  seconds?: number | null;
  replaces?: string[];
}

export interface Plan {
  steps: PlanStep[];
  complete: boolean;
  seconds?: number | null;
  waits: boolean;
}

/** Con qué se abre el panel: cada atajo lo trae ya relleno. */
export interface RequestSeed {
  mode: "want" | "change";
  goal?: Goal | "previous";
  source?: string;
  backend?: "muscriptor" | "high_resolution_piano";
  splitGuitars?: boolean;
  /** Versión para piano que se cambia. */
  trackId?: string;
  /** Recién subida: se puede dejar para luego. */
  firstTime?: boolean;
}

export const SOURCE_LABELS: Record<string, string> = {
  mix: "The whole song · every instrument",
  vocals: "Vocals",
  piano: "Piano",
  bass: "Bass",
  drums: "Drums",
  guitar: "Guitar",
  lead_guitar: "Lead guitar",
  rhythm_guitar: "Rhythm guitar",
  other: "Everything else",
};

export function durationLabel(seconds: number): string {
  if (seconds < 50) return "a few seconds";
  if (seconds < 90) return "~1 min";
  if (seconds < 3600) return `~${Math.round(seconds / 60)} min`;
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.round((seconds % 3600) / 60);
  return minutes ? `~${hours} h ${minutes} min` : `~${hours} h`;
}
