"use client";

import { tempoMark, type Timeline } from "../lib/play-along";
import { TEMPO_MAX, TEMPO_STEP } from "../lib/tempo";

interface Props {
  tempo: number;
  min: number;
  /** Con los compases se dice también a cuántas negras por minuto va. */
  timeline: Timeline | null;
  onChange: (tempo: number) => void;
}

/** Velocidad en % de la original, sin cambiar el tono. */
export default function TempoControl({ tempo, min, timeline, onChange }: Props) {
  const options: number[] = [];
  for (let value = TEMPO_MAX; value >= min; value -= TEMPO_STEP) options.push(value);
  const label = (value: number) => {
    const mark = timeline && tempoMark(timeline, value);
    return mark ? `${value}% · ${mark}` : `${value}%`;
  };
  return (
    <div className={`tempo-control ${tempo === 100 ? "" : "is-changed"}`} role="group" aria-label="Tempo">
      <button type="button" aria-label="Slower" disabled={tempo <= min} onClick={() => onChange(tempo - TEMPO_STEP)}>−</button>
      <select aria-label="Tempo" value={tempo} onChange={(event) => onChange(Number(event.target.value))}>
        {options.map((value) => <option key={value} value={value}>{label(value)}</option>)}
      </select>
      <button type="button" aria-label="Faster" disabled={tempo >= TEMPO_MAX} onClick={() => onChange(tempo + TEMPO_STEP)}>+</button>
    </div>
  );
}
