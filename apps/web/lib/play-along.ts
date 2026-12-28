import type { LineBar } from "./engraving";
import type { Click } from "./song-audio";
import { soundStart, type Waveform } from "./waveforms";

export interface TimelineBar {
  number: number;
  /** [negra desde el comienzo del compás, segundo de la canción], hasta el final del compás. */
  points: Array<[number, number]>;
}

export interface Timeline {
  numerator: number;
  denominator: number;
  /** Negras que faltan al primer compás si es una anacrusa. */
  pickup: number;
  /** Lo que está transportada la partitura respecto a la grabación. */
  semitones: number;
  bars: TimelineBar[];
}

/** El compás de entrada: se marca entero y la música empieza justo cuando acaba. */
export interface CountIn {
  start: number;
  end: number;
  clicks: Click[];
  /** Compás impreso sobre el que pasa la barra; sin él se dibuja aparte, fuera de la partitura. */
  printedBar: number | null;
}

export const barStart = (bar: TimelineBar) => bar.points[0][1];
export const barEnd = (bar: TimelineBar) => bar.points[bar.points.length - 1][1];
const barLength = (bar: TimelineBar) => bar.points[bar.points.length - 1][0];

function interpolate(points: Array<[number, number]>, value: number): number {
  for (let i = 1; i < points.length; i += 1) {
    const [fromX, fromY] = points[i - 1];
    const [toX, toY] = points[i];
    if (value <= toX || i === points.length - 1) {
      return toX === fromX ? fromY : fromY + ((value - fromX) / (toX - fromX)) * (toY - fromY);
    }
  }
  return points[0][1];
}

export function countIn(timeline: Timeline, bar: number): CountIn {
  const full = (timeline.numerator * 4) / timeline.denominator;
  const step = 4 / timeline.denominator;
  const compound = timeline.denominator === 8 && timeline.numerator % 3 === 0;
  const end = barStart(timeline.bars[bar]);
  const previous = timeline.bars[bar - 1];
  const printed = previous !== undefined && Math.abs(barLength(previous) - full) < 0.01;
  // Sin un compás entero antes, se cuenta al tempo del primero que lo sea.
  const model =
    timeline.bars.slice(bar).find((item) => Math.abs(barLength(item) - full) < 0.01) ??
    timeline.bars[bar];
  const length = ((barEnd(model) - barStart(model)) / barLength(model)) * full;
  const start = printed ? barStart(previous) : end - length;
  // Una anacrusa entra en su sitio: se cuentan los tiempos que le tocan delante.
  const skipped = bar === 0 ? timeline.pickup : 0;
  const clicks: Click[] = [];
  for (let quarter = 0; quarter < full - 0.001; quarter += step) {
    const place = (skipped + quarter) % full;
    const strong = compound ? place % 1.5 < 0.001 : place < 0.001;
    clicks.push({
      time: printed
        ? interpolate(previous.points, quarter)
        : start + (quarter / full) * length,
      label: Math.floor(place / step + 0.001) + 1,
      accent: strong,
    });
  }
  return { start, end, clicks, printedBar: printed ? bar - 1 : null };
}

/** Compás impreso que suena en un segundo de la canción. */
export function barAt(timeline: Timeline, seconds: number): number {
  let low = 0;
  let high = timeline.bars.length - 1;
  while (low < high) {
    const middle = Math.ceil((low + high) / 2);
    if (barStart(timeline.bars[middle]) <= seconds) low = middle;
    else high = middle - 1;
  }
  return low;
}

/** Dónde va la barra dentro del compás: pasa por cada nota justo cuando suena. */
export function playheadX(bar: TimelineBar, line: LineBar, seconds: number): number {
  const byTime = bar.points.map(([quarter, time]): [number, number] => [time, quarter]);
  const quarter = Math.min(barLength(bar), Math.max(0, interpolate(byTime, seconds)));
  const marks: Array<[number, number]> = line.marks.map((mark) => [mark.quarter, mark.x]);
  if (marks[marks.length - 1][0] < barLength(bar)) marks.push([barLength(bar), line.right]);
  return interpolate(marks, quarter);
}

export interface PlayAlongTrack {
  id: string;
  label: string;
  url: string;
  color: string;
  kind: "mix" | "stem";
}

/** Al elegir el original se quitan las pistas, y al revés: el original ya las lleva dentro. */
export function toggleTrack(
  mix: Map<string, number>,
  tracks: PlayAlongTrack[],
  track: PlayAlongTrack,
): Map<string, number> {
  const next = new Map(mix);
  if (next.delete(track.id)) return next;
  for (const other of tracks) if (other.kind !== track.kind) next.delete(other.id);
  return next.set(track.id, 0.86);
}

export const trackName = (track: PlayAlongTrack) => (track.kind === "mix" ? "Original" : track.label);

/** Si todo lo elegido calla más de dos compases, cuándo entra: sin avisar parecería que no funciona. */
export function lateEntry(
  timeline: Timeline | null,
  waveforms: Map<string, Waveform> | undefined,
  tracks: PlayAlongTrack[],
  mix: Map<string, number>,
  fromBar: number,
): { bar: number; text: string } | null {
  if (!timeline || !waveforms || mix.size === 0) return null;
  const { bars } = timeline;
  const seconds = soundStart(waveforms, mix.keys(), barStart(bars[fromBar]));
  if (seconds === null || seconds <= barEnd(bars[Math.min(fromBar + 1, bars.length - 1)])) return null;
  const only = mix.size === 1 ? tracks.find((track) => mix.has(track.id)) : undefined;
  const time = `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, "0")}`;
  return {
    bar: barAt(timeline, seconds + 0.12),
    text: `${only ? trackName(only) : "Mix"} starts at ${time}`,
  };
}

/** Pulsos por minuto a una velocidad: negras, o negras con puntillo en los compases compuestos. */
export function tempoMark(timeline: Timeline, tempo: number): string | null {
  const { bars, numerator, denominator } = timeline;
  if (bars.length === 0) return null;
  const quarters = bars.reduce((sum, bar) => sum + barLength(bar), 0);
  const seconds = barEnd(bars[bars.length - 1]) - barStart(bars[0]);
  if (seconds <= 0) return null;
  const dotted = denominator === 8 && numerator % 3 === 0 && numerator > 3;
  const beats = quarters / (dotted ? 1.5 : 1);
  return `♩${dotted ? "." : ""} ${Math.round(((beats * 60) / seconds) * (tempo / 100))}`;
}
