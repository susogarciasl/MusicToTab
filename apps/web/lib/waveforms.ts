import { useEffect, useState } from "react";
import { apiFetch } from "./api";

/** Cuánto suena una pista a lo largo de la canción. */
export interface Waveform {
  step_seconds: number;
  /** Volumen de cada tramo, en dBFS. */
  levels: number[];
}

/** Por debajo no se oye: son los restos que deja la separación. */
const AUDIBLE_DB = -45;
const LOWEST_DB = -50;
const HIGHEST_DB = -10;

const known = new Map<string, Waveform>();

/** Los de las pistas que se vayan sabiendo. Se piden de una en una: la primera vez se calculan. */
export function useWaveforms(projectId: string, ids: string[]): Map<string, Waveform> {
  const [waveforms, setWaveforms] = useState<Map<string, Waveform>>(new Map());
  const signature = ids.join("|");
  useEffect(() => {
    let cancelled = false;
    const wanted = signature.split("|").filter(Boolean);
    const publish = () =>
      setWaveforms(new Map(wanted.flatMap((id) => (known.has(id) ? [[id, known.get(id)!]] : []))));
    publish();
    void (async () => {
      for (const id of wanted) {
        if (cancelled) return;
        if (known.has(id)) continue;
        try {
          known.set(
            id,
            await apiFetch<Waveform>(`/v1/projects/${projectId}/assets/${id}/waveform`, {}, true),
          );
        } catch {
          continue; // Sin el dibujo la pista se oye igual.
        }
        if (!cancelled) publish();
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [projectId, signature]);
  return waveforms;
}

/** Altura de cada barra del dibujo, de 0 a 1. En silencio, 0. */
export function waveformBars(waveform: Waveform | undefined, bars: number): number[] {
  const levels = waveform?.levels ?? [];
  return Array.from({ length: bars }, (_, index) => {
    const from = Math.floor((index * levels.length) / bars);
    const to = Math.max(from + 1, Math.floor(((index + 1) * levels.length) / bars));
    const loudest = Math.max(LOWEST_DB, ...levels.slice(from, to));
    return Math.min(1, (loudest - LOWEST_DB) / (HIGHEST_DB - LOWEST_DB));
  });
}

/**
 * Segundo en el que empieza a oírse alguna de estas pistas a partir de otro. null si no se oye nada
 * más o si aún falta por saber alguna: vale más callar que equivocarse.
 */
export function soundStart(
  waveforms: Map<string, Waveform>,
  ids: Iterable<string>,
  from: number,
): number | null {
  let first: number | null = null;
  for (const id of ids) {
    const waveform = waveforms.get(id);
    if (!waveform) return null;
    const { levels, step_seconds: step } = waveform;
    for (let index = Math.max(0, Math.floor(from / step)); index < levels.length; index += 1) {
      if (levels[index] < AUDIBLE_DB) continue;
      const start = Math.max(from, index * step);
      if (first === null || start < first) first = start;
      break;
    }
  }
  return first;
}
