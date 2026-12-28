"use client";

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { Smplr } from "smplr";
import { apiFetch } from "../lib/api";
import { useModalFocusTrap } from "../lib/modal-focus";
import type { MusicalEvent } from "../lib/score";
import {
  barAt,
  barStart,
  countIn,
  lateEntry,
  toggleTrack as toggleRecording,
  trackName,
  type CountIn,
  type PlayAlongTrack,
  type Timeline,
} from "../lib/play-along";
import { DRUMS, openInstrument, transpose } from "../lib/score-synth";
import { SongAudio, takeStage, wakeAudio, type AskRendition } from "../lib/song-audio";
import { NOTES_TEMPO_MIN, RECORDING_TEMPO_MIN, TEMPO_SETTLE_MS } from "../lib/tempo";
import type { Waveform } from "../lib/waveforms";
import PianoKeyboardPlayer, {
  assignPianoHands,
  type PianoHand,
} from "./PianoKeyboardPlayer";
import TempoControl from "./TempoControl";
import type { PlayerTrackOption } from "./SelectableTrackPlayer";

type MidiView = "piano_roll" | "tablature" | "drum_kit" | "score";

interface MidiNote {
  id: string;
  versionId: string;
  instrument: string;
  start: number;
  duration: number;
  pitch: number;
  velocity: number;
  drumClass?: string;
  drumSample?: string;
  string?: number;
  fret?: number;
}

interface Props {
  tracks: PlayerTrackOption[];
  /** Pista que se abre sola: el arreglo recién creado. */
  initialVersionId?: string | null;
  silenced?: boolean;
  /** La grabación: sus pistas se pueden poner de fondo para tocar encima. */
  recordings?: PlayAlongTrack[];
  recordingDuration?: number | null;
  waveforms?: Map<string, Waveform>;
  freshUrl?: (trackId: string) => Promise<string | null>;
  askRendition?: AskRendition;
  onTempoChange?: (tempo: number) => void;
  onPlayAlong?: (track: PlayerTrackOption, semitones: number) => void;
  onChangeVersion?: (track: PlayerTrackOption) => void;
  onMakePiano?: () => void;
  onRenameTrack?: (track: PlayerTrackOption) => Promise<void>;
  onAssignInstrument?: (track: PlayerTrackOption, instrument: string) => Promise<void>;
  onDeleteTrack?: (track: PlayerTrackOption) => Promise<void>;
}

const VIEW_LABELS: Record<MidiView, string> = {
  piano_roll: "Piano roll",
  tablature: "Tablature",
  drum_kit: "Drum kit",
  score: "Score",
};

const SIGNIFICANT_MIDI_INSTRUMENTS = [
  ["acoustic_piano", "Acoustic piano"],
  ["electric_piano", "Electric piano"],
  ["organ", "Organ"],
  ["guitar", "Acoustic guitar"],
  ["clean_electric_guitar", "Electric guitar"],
  ["distorted_electric_guitar", "Distorted guitar"],
  ["bass", "Bass"],
  ["violin", "Violin"],
  ["string_ensemble", "String ensemble"],
  ["trumpet", "Trumpet"],
  ["alto_sax", "Alto sax"],
  ["oboe", "Oboe"],
  ["clarinet", "Clarinet"],
  ["flutes", "Flute"],
  ["drums", "Drums"],
] as const;

type MidiInstrumentOption = readonly [string, string];

function readableInstrumentName(instrument: string): string {
  return instrument
    .split("_")
    .filter(Boolean)
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(" ");
}

function significantMidiInstrumentOptions(currentInstrument: string): MidiInstrumentOption[] {
  const options: MidiInstrumentOption[] = [...SIGNIFICANT_MIDI_INSTRUMENTS];
  if (options.some(([value]) => value === currentInstrument)) return options;

  const normalized = currentInstrument.toLowerCase();
  const replacement = normalized.includes("piano")
    ? "acoustic_piano"
    : normalized.includes("guitar")
      ? "guitar"
      : normalized.includes("bass")
        ? "bass"
        : normalized.includes("string") || normalized === "viola" || normalized === "cello"
          ? "string_ensemble"
          : normalized.includes("brass") || normalized === "trombone" || normalized === "tuba"
            ? "trumpet"
            : normalized.includes("sax")
              ? "alto_sax"
              : normalized.includes("flute")
                ? "flutes"
                : "clarinet";
  const replacementIndex = options.findIndex(([value]) => value === replacement);
  options[replacementIndex] = [currentInstrument, readableInstrumentName(currentInstrument)];
  return options;
}

const NOTE_NAMES = ["C", "C♯", "D", "E♭", "E", "F", "F♯", "G", "A♭", "A", "B♭", "B"];
const VISUAL_WINDOW = 9;
const VISUAL_PAST = 1.4;
const PIANO_LOOKAHEAD = 6;
const PIANO_RENDER_BUFFER = 0.75;
const VISUAL_STATE_INTERVAL_MS = 50;
const PIANO_MIN = 21;
const PIANO_MAX = 108;
const STUDIO_INSTRUMENT_VOLUME = 88;
const WHITE_CLASSES = new Set([0, 2, 4, 5, 7, 9, 11]);
const PIANO_PITCHES = Array.from(
  { length: PIANO_MAX - PIANO_MIN + 1 },
  (_, index) => PIANO_MIN + index,
);
const WHITE_PITCHES = PIANO_PITCHES.filter((pitch) => WHITE_CLASSES.has(pitch % 12));

function formatTime(seconds: number): string {
  const safe = Number.isFinite(seconds) ? Math.max(0, seconds) : 0;
  return `${Math.floor(safe / 60)}:${(safe % 60).toFixed(1).padStart(4, "0")}`;
}

function defaultView(instrument: string): MidiView {
  if (instrument.includes("piano")) return "piano_roll";
  if (instrument.includes("guitar") || instrument.includes("bass")) return "tablature";
  if (instrument === "drums") return "drum_kit";
  return "score";
}

function midiName(pitch: number): string {
  return `${NOTE_NAMES[pitch % 12]}${Math.floor(pitch / 12) - 1}`;
}

function stringSetup(instrument: string): number[] {
  return instrument.includes("bass") ? [43, 38, 33, 28] : [64, 59, 55, 50, 45, 40];
}

function tablatureFor(note: MidiNote): { string: number; fret: number } {
  if (note.string && note.fret !== undefined) return { string: note.string, fret: note.fret };
  const tuning = stringSetup(note.instrument);
  let best = { string: tuning.length, fret: Math.max(0, note.pitch - tuning.at(-1)!) };
  tuning.forEach((openPitch, index) => {
    const fret = note.pitch - openPitch;
    if (fret >= 0 && fret <= 24 && fret < best.fret) best = { string: index + 1, fret };
  });
  return best;
}

function pianoGeometry(pitch: number): { left: number; width: number; white: boolean } | null {
  if (pitch < PIANO_MIN || pitch > PIANO_MAX) return null;
  const whiteBefore = WHITE_PITCHES.filter((candidate) => candidate < pitch).length;
  const whiteWidth = 100 / WHITE_PITCHES.length;
  const white = WHITE_CLASSES.has(pitch % 12);
  if (white) return { left: whiteBefore * whiteWidth, width: whiteWidth, white };
  const width = whiteWidth * 0.62;
  return { left: whiteBefore * whiteWidth - width / 2, width, white };
}

function pianoGeometryForRange(
  pitch: number,
  minPitch: number,
  maxPitch: number,
): { left: number; width: number; white: boolean } | null {
  if (pitch < minPitch || pitch > maxPitch) return null;
  const whites = PIANO_PITCHES.filter(
    (candidate) => candidate >= minPitch && candidate <= maxPitch && WHITE_CLASSES.has(candidate % 12),
  );
  if (whites.length === 0) return pianoGeometry(pitch);
  const whiteBefore = whites.filter((candidate) => candidate < pitch).length;
  const whiteWidth = 100 / whites.length;
  const white = WHITE_CLASSES.has(pitch % 12);
  if (white) return { left: whiteBefore * whiteWidth, width: whiteWidth, white };
  const width = whiteWidth * 0.62;
  return { left: whiteBefore * whiteWidth - width / 2, width, white };
}

function MidiTrackStateControls({
  label,
  color,
  selected,
  muted,
  solo,
  onToggleSelected,
  onToggleMuted,
  onToggleSolo,
}: {
  label: string;
  color: string;
  selected: boolean;
  muted: boolean;
  solo: boolean;
  onToggleSelected: () => void;
  onToggleMuted: () => void;
  onToggleSolo: () => void;
}) {
  return (
    <div className="midi-track-state-controls" role="group" aria-label={`${label} playback state`}>
      <button
        type="button"
        className={`midi-track-state-button is-select ${selected ? "is-on" : ""}`}
        aria-label={`Include ${label} in playback`}
        aria-pressed={selected}
        title="Include track"
        onClick={(event) => {
          event.stopPropagation();
          onToggleSelected();
        }}
      >
        <i style={{ background: color }} />
      </button>
      <button
        type="button"
        className={`midi-track-state-button is-mute ${muted ? "is-on" : ""}`}
        aria-label={`Mute ${label}`}
        aria-pressed={muted}
        title="Mute"
        onClick={(event) => {
          event.stopPropagation();
          onToggleMuted();
        }}
      >
        M
      </button>
      <button
        type="button"
        className={`midi-track-state-button is-solo ${solo ? "is-on" : ""}`}
        aria-label={`Solo ${label}`}
        aria-pressed={solo}
        title="Solo"
        onClick={(event) => {
          event.stopPropagation();
          onToggleSolo();
        }}
      >
        S
      </button>
    </div>
  );
}

function DrumKitVisual({ activeDrums }: { activeDrums: ReadonlySet<string> }) {
  const isHit = (...drumClasses: string[]) => drumClasses.some((drumClass) => activeDrums.has(drumClass));

  const drum = ({
    drumClass,
    label,
    x,
    y,
    rx,
    ry,
    depth,
    shell = "teal",
  }: {
    drumClass: string;
    label: string;
    x: number;
    y: number;
    rx: number;
    ry: number;
    depth: number;
    shell?: "teal" | "snare";
  }) => {
    const hit = isHit(drumClass);
    return (
      <g className={`drum-kit-piece drum-${drumClass} ${hit ? "is-hit" : ""}`}>
        <path
          className={`drum-shell drum-shell-${shell}`}
          d={`M ${x - rx} ${y} L ${x - rx} ${y + depth} A ${rx} ${ry} 0 0 0 ${x + rx} ${y + depth} L ${x + rx} ${y} Z`}
        />
        <ellipse className="drum-shell-bottom" cx={x} cy={y + depth} rx={rx} ry={ry} />
        <ellipse className="drum-head" cx={x} cy={y} rx={rx} ry={ry} />
        <ellipse className="drum-rim" cx={x} cy={y} rx={rx} ry={ry} />
        <path className="drum-head-reflection" d={`M ${x - rx * 0.68} ${y - ry * 0.16} Q ${x} ${y - ry * 0.82} ${x + rx * 0.56} ${y - ry * 0.2}`} />
        <line className="drum-lug" x1={x - rx * 0.78} y1={y + ry * 0.2} x2={x - rx * 0.78} y2={y + depth * 0.86} />
        <line className="drum-lug" x1={x + rx * 0.78} y1={y + ry * 0.2} x2={x + rx * 0.78} y2={y + depth * 0.86} />
        <ellipse className="drum-pulse" cx={x} cy={y} rx={rx + 7} ry={ry + 5} />
        <g className="drum-label" transform={`translate(${x}, ${y + depth + ry + 15})`}>
          <rect x="-44" y="-10" width="88" height="20" rx="10" />
          <text textAnchor="middle" dominantBaseline="central">{label}</text>
        </g>
      </g>
    );
  };

  const cymbal = ({
    drumClass,
    label,
    x,
    y,
    rx,
    standBottom,
  }: {
    drumClass: string;
    label: string;
    x: number;
    y: number;
    rx: number;
    standBottom: number;
  }) => {
    const hit = isHit(drumClass);
    return (
      <g className={`drum-kit-piece drum-${drumClass} ${hit ? "is-hit" : ""}`}>
        <g className="cymbal-stand">
          <line x1={x} y1={y + 4} x2={x} y2={standBottom} />
          <line x1={x} y1={standBottom} x2={x - 34} y2={standBottom + 38} />
          <line x1={x} y1={standBottom} x2={x + 35} y2={standBottom + 38} />
        </g>
        <ellipse className="cymbal-edge" cx={x} cy={y + 5} rx={rx} ry={rx * 0.19} />
        <ellipse className="cymbal-face" cx={x} cy={y} rx={rx} ry={rx * 0.19} />
        <ellipse className="cymbal-groove" cx={x} cy={y} rx={rx * 0.72} ry={rx * 0.135} />
        <ellipse className="cymbal-bell" cx={x} cy={y - 1} rx={rx * 0.19} ry={rx * 0.075} />
        <path className="cymbal-reflection" d={`M ${x - rx * 0.76} ${y - 2} Q ${x} ${y - rx * 0.25} ${x + rx * 0.65} ${y - 1}`} />
        <ellipse className="drum-pulse" cx={x} cy={y} rx={rx + 8} ry={rx * 0.25} />
        <g className="drum-label" transform={`translate(${x}, ${y + 31})`}>
          <rect x="-39" y="-10" width="78" height="20" rx="10" />
          <text textAnchor="middle" dominantBaseline="central">{label}</text>
        </g>
      </g>
    );
  };

  const hiHatHit = isHit("hihat_closed", "hihat_open");

  return (
    <div className="studio-drum-kit" role="img" aria-label="Interactive acoustic drum kit viewed from the drummer position">
      <svg viewBox="0 0 1000 520" preserveAspectRatio="xMidYMid meet" aria-hidden="true">
        <defs>
          <linearGradient id="drumChrome" x1="0" x2="1">
            <stop offset="0" stopColor="#526070" />
            <stop offset="0.18" stopColor="#dce7ec" />
            <stop offset="0.42" stopColor="#667583" />
            <stop offset="0.67" stopColor="#f4fafb" />
            <stop offset="1" stopColor="#44515f" />
          </linearGradient>
          <linearGradient id="drumTealShell" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0" stopColor="#071c24" />
            <stop offset="0.22" stopColor="#0e6570" />
            <stop offset="0.5" stopColor="#27a7aa" />
            <stop offset="0.76" stopColor="#0d5664" />
            <stop offset="1" stopColor="#061820" />
          </linearGradient>
          <linearGradient id="drumSnareShell" x1="0" x2="1">
            <stop offset="0" stopColor="#303943" />
            <stop offset="0.24" stopColor="#e0e5e8" />
            <stop offset="0.52" stopColor="#6e7a83" />
            <stop offset="0.78" stopColor="#f3f6f7" />
            <stop offset="1" stopColor="#37414b" />
          </linearGradient>
          <radialGradient id="drumHead" cx="42%" cy="34%" r="70%">
            <stop offset="0" stopColor="#e8edf0" />
            <stop offset="0.64" stopColor="#aeb8be" />
            <stop offset="0.86" stopColor="#76838d" />
            <stop offset="1" stopColor="#27313b" />
          </radialGradient>
          <radialGradient id="kickHead" cx="43%" cy="34%" r="70%">
            <stop offset="0" stopColor="#283740" />
            <stop offset="0.65" stopColor="#0c171d" />
            <stop offset="1" stopColor="#02070a" />
          </radialGradient>
          <linearGradient id="cymbalFace" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0" stopColor="#76601b" />
            <stop offset="0.22" stopColor="#f4d46b" />
            <stop offset="0.48" stopColor="#9a7622" />
            <stop offset="0.72" stopColor="#f8dc79" />
            <stop offset="1" stopColor="#695016" />
          </linearGradient>
          <radialGradient id="drumHit" cx="50%" cy="50%" r="60%">
            <stop offset="0" stopColor="#fff7c4" />
            <stop offset="0.38" stopColor="#ffd764" />
            <stop offset="1" stopColor="#d47d12" />
          </radialGradient>
          <filter id="kitShadow" x="-50%" y="-50%" width="200%" height="220%">
            <feDropShadow dx="0" dy="9" stdDeviation="8" floodColor="#000" floodOpacity=".7" />
          </filter>
          <filter id="drumHitGlow" x="-70%" y="-70%" width="240%" height="240%">
            <feGaussianBlur stdDeviation="8" result="blur" />
            <feFlood floodColor="#ffd65c" floodOpacity=".9" result="color" />
            <feComposite in="color" in2="blur" operator="in" result="glow" />
            <feMerge><feMergeNode in="glow" /><feMergeNode in="SourceGraphic" /></feMerge>
          </filter>
        </defs>

        <ellipse className="drum-stage-light" cx="500" cy="386" rx="430" ry="118" />
        <path className="drum-rug" d="M 86 440 L 205 151 L 809 151 L 922 440 Z" />

        <g className="drum-hardware" filter="url(#kitShadow)">
          <line x1="430" y1="222" x2="390" y2="333" />
          <line x1="582" y1="222" x2="625" y2="333" />
          <line x1="382" y1="336" x2="342" y2="397" />
          <line x1="382" y1="336" x2="420" y2="398" />
          <line x1="710" y1="349" x2="676" y2="420" />
          <line x1="710" y1="349" x2="750" y2="420" />
        </g>

        {cymbal({ drumClass: "crash", label: "Crash", x: 246, y: 105, rx: 96, standBottom: 310 })}
        {cymbal({ drumClass: "ride", label: "Ride", x: 782, y: 125, rx: 112, standBottom: 335 })}

        <g className={`drum-kit-piece drum-hihat ${hiHatHit ? "is-hit" : ""}`}>
          <g className="cymbal-stand">
            <line x1="151" y1="198" x2="151" y2="378" />
            <line x1="151" y1="378" x2="119" y2="421" />
            <line x1="151" y1="378" x2="184" y2="421" />
            <line x1="151" y1="378" x2="151" y2="438" />
            <path className="hihat-pedal" d="M 132 440 L 170 440 L 160 458 L 141 458 Z" />
          </g>
          <ellipse className="cymbal-edge" cx="151" cy="208" rx="76" ry="14" />
          <ellipse className="cymbal-face hihat-bottom" cx="151" cy="202" rx="76" ry="14" />
          <ellipse className="cymbal-face" cx="151" cy="195" rx="76" ry="14" />
          <ellipse className="cymbal-bell" cx="151" cy="194" rx="15" ry="5" />
          <path className="cymbal-reflection" d="M 95 194 Q 151 177 200 193" />
          <ellipse className="drum-pulse" cx="151" cy="195" rx="84" ry="21" />
          <g className="drum-label" transform="translate(151, 235)">
            <rect x="-42" y="-10" width="84" height="20" rx="10" />
            <text textAnchor="middle" dominantBaseline="central">Hi-hat</text>
          </g>
        </g>

        {drum({ drumClass: "tom_low", label: "Low tom", x: 691, y: 317, rx: 72, ry: 33, depth: 48 })}
        {drum({ drumClass: "tom_mid", label: "Mid tom", x: 563, y: 215, rx: 61, ry: 29, depth: 41 })}
        {drum({ drumClass: "tom_high", label: "High tom", x: 434, y: 211, rx: 56, ry: 27, depth: 38 })}
        {drum({ drumClass: "snare", label: "Snare", x: 316, y: 323, rx: 70, ry: 31, depth: 33, shell: "snare" })}

        <g className={`drum-kit-piece drum-kick ${isHit("kick") ? "is-hit" : ""}`} filter="url(#kitShadow)">
          <path className="kick-shell" d="M 425 326 Q 500 285 576 326 L 590 418 Q 501 464 410 418 Z" />
          <ellipse className="kick-rim-back" cx="500" cy="335" rx="89" ry="69" />
          <ellipse className="kick-head" cx="500" cy="357" rx="92" ry="82" />
          <ellipse className="kick-rim" cx="500" cy="357" rx="94" ry="84" />
          <ellipse className="kick-port" cx="550" cy="387" rx="17" ry="14" />
          <path className="kick-highlight" d="M 449 315 Q 500 284 549 313" />
          <circle className="drum-pulse" cx="500" cy="357" r="101" />
          <g className="drum-logo" transform="translate(500, 357)">
            <circle r="21" />
            <path d="M -9 11 L -9 -11 L 0 2 L 9 -11 L 9 11" />
          </g>
          <g className="kick-pedal">
            <line x1="500" y1="424" x2="500" y2="470" />
            <circle cx="500" cy="416" r="8" />
            <path d="M 477 474 L 523 474 L 512 495 L 488 495 Z" />
          </g>
          <g className="drum-label" transform="translate(500, 502)">
            <rect x="-48" y="-10" width="96" height="20" rx="10" />
            <text textAnchor="middle" dominantBaseline="central">Bass drum</text>
          </g>
        </g>
      </svg>
    </div>
  );
}

/** Un arreglo ya contiene la canción entera: suena solo, no encima de las transcripciones. */
function initialSelection(tracks: PlayerTrackOption[], opened?: string | null): string[] {
  if (opened && tracks.some((track) => track.versionId === opened)) return [opened];
  const transcribed = tracks.filter((track) => !track.isArrangement);
  return (transcribed.length > 0 ? transcribed : tracks.slice(0, 1)).map((track) => track.versionId);
}

export default function MidiStudioPlayer({
  tracks,
  initialVersionId = null,
  silenced = false,
  recordings = [],
  recordingDuration,
  waveforms,
  freshUrl,
  askRendition,
  onTempoChange,
  onPlayAlong,
  onChangeVersion,
  onMakePiano,
  onRenameTrack,
  onAssignInstrument,
  onDeleteTrack,
}: Props) {
  const contextRef = useRef<AudioContext | null>(null);
  const instrumentsRef = useRef(new Map<string, Smplr>());
  const instrumentReadyRef = useRef(new Map<string, Promise<void>>());
  const scheduledRef = useRef<Array<(time?: number) => void>>([]);
  const animationRef = useRef<number | null>(null);
  const playbackGenerationRef = useRef(0);
  const restartTimerRef = useRef<number | null>(null);
  const playingRef = useRef(false);
  const playbackIntentRef = useRef(false);
  const pianoNotesLayerRef = useRef<HTMLDivElement | null>(null);
  const pianoVisualBaseRef = useRef(0);
  const lastVisualStateUpdateRef = useRef(0);
  const playbackStartRef = useRef(0);
  const offsetRef = useRef(0);
  /** Velocidad elegida, en %, y la que lleva lo que suena: con grabación, el cambio espera a tenerla. */
  const [tempo, setTempo] = useState(100);
  const tempoRef = useRef(100);
  const speedRef = useRef(1);
  const tempoTimerRef = useRef(0);
  const [preparing, setPreparing] = useState(false);
  const transposeRef = useRef(0);
  const durationRef = useRef(0);
  const selectedRef = useRef(new Set(initialSelection(tracks, initialVersionId)));
  const mutedRef = useRef(new Set<string>());
  const soloRef = useRef(new Set<string>());
  const [selected, setSelected] = useState<Set<string>>(new Set(selectedRef.current));
  const [muted, setMuted] = useState<Set<string>>(new Set());
  const [solo, setSolo] = useState<Set<string>>(new Set());
  const [focusedId, setFocusedId] = useState(
    tracks.find((track) => track.versionId === initialVersionId)?.versionId ??
      tracks[0]?.versionId ??
      "",
  );
  const [views, setViews] = useState<Record<string, MidiView>>(
    Object.fromEntries(tracks.map((track) => [track.versionId, defaultView(track.instrument)])),
  );
  const [eventsByTrack, setEventsByTrack] = useState<Record<string, MidiNote[]>>({});
  const [loadingEvents, setLoadingEvents] = useState(true);
  const [loadingAudio, setLoadingAudio] = useState(false);
  const [playing, setPlaying] = useState(false);
  const [position, setPosition] = useState(0);
  const [semitones, setSemitones] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [trackMenuOpen, setTrackMenuOpen] = useState(false);
  const [fullKeyboard, setFullKeyboard] = useState(false);
  const [performanceMode, setPerformanceMode] = useState(false);
  const [trackActionBusy, setTrackActionBusy] = useState(false);
  const trackSheetRef = useModalFocusTrap<HTMLDivElement>(trackMenuOpen, () => setTrackMenuOpen(false));
  const reducedMotionRef = useRef(false);

  // Con qué se toca: las notas sintetizadas, pistas de la grabación, o las dos cosas.
  const songRef = useRef<SongAudio | null>(null);
  const [backing, setBacking] = useState<Map<string, number>>(new Map());
  const backingRef = useRef(backing);
  const [notesOn, setNotesOn] = useState(true);
  const notesOnRef = useRef(true);
  /** Lo que suena ahora lleva el reloj de la grabación. */
  const withRecordingRef = useRef(false);
  const leadRef = useRef<CountIn | null>(null);
  const [count, setCount] = useState<number | null>(null);
  const [timeline, setTimeline] = useState<Timeline | null>(null);
  const [heardFrom, setHeardFrom] = useState(0);
  const recordingsRef = useRef(recordings);
  recordingsRef.current = recordings;
  const freshUrlRef = useRef(freshUrl);
  freshUrlRef.current = freshUrl;

  useEffect(() => {
    const preference = window.matchMedia("(prefers-reduced-motion: reduce)");
    const update = () => { reducedMotionRef.current = preference.matches; };
    update();
    preference.addEventListener("change", update);
    return () => preference.removeEventListener("change", update);
  }, []);

  const signature = tracks.map((track) => track.versionId).join("|");

  useEffect(() => {
    let cancelled = false;
    setLoadingEvents(true);
    Promise.all(
      tracks.map(async (track) => {
        const payload = await apiFetch<{ events: MusicalEvent[] }>(
          `/v1/score-versions/${track.versionId}/events`,
          {},
          true,
        );
        const notes = payload.events
          .filter(
            (event) =>
              (event.type === "note" && event.pitch_midi !== null && event.pitch_midi !== undefined) ||
              (event.type === "drum_hit" && event.drum_class),
          )
          .map((event): MidiNote => {
            const drum = event.type === "drum_hit" ? DRUMS[event.drum_class ?? ""] : undefined;
            return {
              id: event.id,
              versionId: track.versionId,
              instrument: track.instrument,
              start: Math.max(0, event.time_seconds),
              duration: Math.max(0.05, event.duration_seconds),
              pitch: drum?.pitch ?? (event.pitch_midi as number),
              velocity: Math.max(1, Math.min(127, event.velocity ?? 80)),
              drumClass: event.drum_class ?? undefined,
              drumSample: drum?.sample,
              string: event.tablature?.string,
              fret: event.tablature?.fret,
            };
          })
          .sort((left, right) => left.start - right.start || left.pitch - right.pitch);
        return [track.versionId, notes] as const;
      }),
    )
      .then((entries) => {
        if (!cancelled) setEventsByTrack(Object.fromEntries(entries));
      })
      .catch((caught) => {
        if (!cancelled) setError(caught instanceof Error ? caught.message : "Could not load MIDI tracks");
      })
      .finally(() => {
        if (!cancelled) setLoadingEvents(false);
      });
    return () => {
      cancelled = true;
    };
  }, [signature, tracks]);

  useEffect(() => {
    const valid = new Set(tracks.map((track) => track.versionId));
    const next = new Set([...selectedRef.current].filter((id) => valid.has(id)));
    if (next.size === 0 && tracks[0]) next.add(tracks[0].versionId);
    selectedRef.current = next;
    setSelected(new Set(next));
    const nextMuted = new Set([...mutedRef.current].filter((id) => valid.has(id)));
    mutedRef.current = nextMuted;
    setMuted(new Set(nextMuted));
    const nextSolo = new Set([...soloRef.current].filter((id) => valid.has(id)));
    soloRef.current = nextSolo;
    setSolo(new Set(nextSolo));
    if (!valid.has(focusedId)) setFocusedId(tracks[0]?.versionId ?? "");
    setViews((current) => ({
      ...Object.fromEntries(tracks.map((track) => [track.versionId, defaultView(track.instrument)])),
      ...current,
    }));
  }, [focusedId, signature, tracks]);

  const selectedNotes = useMemo(
    () => [...selected].flatMap((id) => eventsByTrack[id] ?? []),
    [eventsByTrack, selected],
  );
  const duration = useMemo(
    () =>
      Math.max(
        backing.size > 0 ? (recordingDuration ?? 0) : 0,
        ...selectedNotes.map((note) => note.start + note.duration),
      ),
    [backing, recordingDuration, selectedNotes],
  );

  useEffect(() => {
    durationRef.current = duration;
    if (offsetRef.current > duration) {
      offsetRef.current = duration;
      setPosition(duration);
    }
  }, [duration]);

  useLayoutEffect(() => {
    pianoVisualBaseRef.current = position;
    if (pianoNotesLayerRef.current && !reducedMotionRef.current) {
      pianoNotesLayerRef.current.style.transform = "translate3d(0, 0, 0)";
    }
  }, [position]);

  const cancelAudio = useCallback(() => {
    if (animationRef.current !== null) {
      window.cancelAnimationFrame(animationRef.current);
      animationRef.current = null;
    }
    songRef.current?.stop();
    leadRef.current = null;
    setCount(null);
    const now = contextRef.current?.currentTime;
    scheduledRef.current.forEach((stop) => {
      try {
        stop(now);
      } catch {
        // Una muestra ya finalizada no necesita cancelación.
      }
    });
    scheduledRef.current = [];
    instrumentsRef.current.forEach((instrument) => {
      instrument.output.volume = 0;
      instrument.stop();
    });
  }, []);

  useEffect(
    () => () => {
      playbackGenerationRef.current += 1;
      playingRef.current = false;
      playbackIntentRef.current = false;
      if (restartTimerRef.current !== null) {
        window.clearTimeout(restartTimerRef.current);
        restartTimerRef.current = null;
      }
      window.clearTimeout(tempoTimerRef.current);
      cancelAudio();
      instrumentsRef.current.forEach((instrument) => instrument.dispose());
      instrumentReadyRef.current.clear();
      contextRef.current?.close().catch(() => undefined);
    },
    [cancelAudio],
  );

  function sourcePosition(): number {
    if (playingRef.current && withRecordingRef.current && songRef.current) {
      // Durante la entrada aún no se ha pasado de donde se empieza.
      if (leadRef.current) return leadRef.current.end;
      return Math.max(0, Math.min(durationRef.current, songRef.current.position));
    }
    const context = contextRef.current;
    if (!context || !playingRef.current) return offsetRef.current;
    return Math.min(
      durationRef.current,
      offsetRef.current + Math.max(0, context.currentTime - playbackStartRef.current) * speedRef.current,
    );
  }

  function audibleTrackIds(): Set<string> {
    const hasSolo = soloRef.current.size > 0;
    return new Set(
      [...selectedRef.current].filter(
        (id) =>
          !mutedRef.current.has(id) && (!hasSolo || soloRef.current.has(id)),
      ),
    );
  }

  const animate = useCallback(() => {
    const context = contextRef.current;
    const song = withRecordingRef.current ? songRef.current : null;
    if (!song && !context) return;
    const current = Math.min(
      durationRef.current,
      song
        ? song.position
        : offsetRef.current + Math.max(0, context!.currentTime - playbackStartRef.current) * speedRef.current,
    );
    const lead = leadRef.current;
    if (lead) {
      const passed = lead.clicks.filter((click) => click.time <= current + 0.01);
      setCount(current < lead.end ? (passed[passed.length - 1]?.label ?? null) : null);
      if (current >= lead.end) leadRef.current = null;
    }
    const visualDelta = current - pianoVisualBaseRef.current;
    if (pianoNotesLayerRef.current) {
      pianoNotesLayerRef.current.style.transform = `translate3d(0, ${(visualDelta / PIANO_LOOKAHEAD) * 100}%, 0)`;
    }
    const frameTime = performance.now();
    if (frameTime - lastVisualStateUpdateRef.current >= VISUAL_STATE_INTERVAL_MS) {
      lastVisualStateUpdateRef.current = frameTime;
      setPosition(current);
    }
    if (current >= durationRef.current - 0.01) {
      cancelAudio();
      offsetRef.current = durationRef.current;
      playingRef.current = false;
      playbackIntentRef.current = false;
      setPlaying(false);
      return;
    }
    animationRef.current = window.requestAnimationFrame(animate);
  }, [cancelAudio]);

  async function ensureInstruments(context: AudioContext) {
    const audible = audibleTrackIds();
    const missing = tracks.filter(
      (track) => audible.has(track.versionId) && !instrumentsRef.current.has(track.versionId),
    );
    const alreadyLoading = [...audible].some((id) => instrumentReadyRef.current.has(id));
    if (missing.length === 0 && !alreadyLoading) return;
    setLoadingAudio(true);
    try {
      if (missing.length > 0) {
        const smplr = await import("smplr");
        for (const track of missing) {
          if (instrumentsRef.current.has(track.versionId)) continue;
          const instrument = openInstrument(smplr, context, track.instrument);
          instrumentsRef.current.set(track.versionId, instrument);
          let ready: Promise<void>;
          ready = Promise.resolve(instrument.ready)
            .then(() => {
              if (instrumentReadyRef.current.get(track.versionId) === ready) {
                instrumentReadyRef.current.delete(track.versionId);
              }
            })
            .catch((caught) => {
              if (instrumentsRef.current.get(track.versionId) === instrument) {
                instrumentsRef.current.delete(track.versionId);
                instrumentReadyRef.current.delete(track.versionId);
                instrument.dispose();
              }
              throw caught;
            });
          instrumentReadyRef.current.set(track.versionId, ready);
        }
      }
      await Promise.all(
        [...audible].flatMap((id) => {
          const ready = instrumentReadyRef.current.get(id);
          return ready ? [ready] : [];
        }),
      );
    } finally {
      setLoadingAudio(false);
    }
  }

  function schedule(note: MidiNote, instrument: Smplr, startAt: number, offset: number) {
    const end = note.start + note.duration;
    if (end <= offset) return;
    const time = startAt + Math.max(0, note.start - offset) / speedRef.current;
    const durationSeconds = Math.max(
      0.05,
      (end - Math.max(offset, note.start)) / speedRef.current,
    );
    const stop = instrument.start({
      note: note.drumSample ?? transpose(note.pitch, transposeRef.current),
      time,
      duration: durationSeconds,
      velocity: note.velocity,
    });
    scheduledRef.current.push(stop);
  }

  /** Con la grabación de fondo se marca antes un compás, salvo que ya estuviera sonando. */
  async function play(counted = true) {
    if (restartTimerRef.current !== null) {
      window.clearTimeout(restartTimerRef.current);
      restartTimerRef.current = null;
    }
    const generation = playbackGenerationRef.current + 1;
    playbackGenerationRef.current = generation;
    playbackIntentRef.current = true;
    setError(null);
    const recorded = backingRef.current.size > 0 ? songRef.current : null;
    const audible = notesOnRef.current ? audibleTrackIds() : new Set<string>();
    if (audible.size === 0 && !recorded) {
      playbackIntentRef.current = false;
      playingRef.current = false;
      setPlaying(false);
      setError("Select at least one audible MIDI track.");
      return;
    }
    takeStage(giveWayRef.current);
    try {
      // Las dos salidas se abren dentro del toque: después, iPad ya no deja.
      const waking = recorded ? wakeAudio() : null;
      waking?.catch(() => undefined);
      let context = contextRef.current;
      if (!context || context.state === "closed") {
        context = new AudioContext();
        contextRef.current = context;
      }
      const resuming = context.resume();
      if (audible.size > 0) await resuming;
      else resuming.catch(() => undefined);
      if (generation !== playbackGenerationRef.current) return;
      if (audible.size > 0) await ensureInstruments(context);
      await waking;
      if (generation !== playbackGenerationRef.current) return;
      if (offsetRef.current >= durationRef.current - 0.01) {
        offsetRef.current = 0;
        setPosition(0);
      }
      cancelAudio();
      speedRef.current = tempoRef.current / 100;
      withRecordingRef.current = recorded !== null;
      if (recorded) {
        // Su propio tono si la versión está transportada, y el elegido aquí.
        void recorded.setRendition({
          semitones: songSemitonesRef.current + transposeRef.current,
          tempo: tempoRef.current,
        });
        recorded.setMix(backingRef.current);
        let lead: CountIn | null = null;
        if (counted && timeline) {
          lead = countIn(timeline, barAt(timeline, offsetRef.current + 0.01));
          offsetRef.current = Math.max(0, lead.end);
        }
        setLoadingAudio(true);
        const started = await recorded.play({ from: offsetRef.current, lead: lead ?? undefined });
        setLoadingAudio(false);
        if (generation !== playbackGenerationRef.current || !started) return;
        leadRef.current = lead;
        if (timeline) setHeardFrom(barAt(timeline, offsetRef.current + 0.01));
        // Las notas van con el reloj de su salida, puesto en hora con el de la grabación.
        playbackStartRef.current = 
          context.currentTime + (offsetRef.current - recorded.clock) / speedRef.current;
      } else {
        playbackStartRef.current = context.currentTime + 0.18;
      }
      const notesToPlay = [...audible]
        .flatMap((id) => eventsByTrack[id] ?? [])
        .sort(
          (left, right) =>
            left.start - right.start || left.versionId.localeCompare(right.versionId),
        );
      for (const versionId of audible) {
        const instrument = instrumentsRef.current.get(versionId);
        if (instrument) instrument.output.volume = STUDIO_INSTRUMENT_VOLUME;
      }
      for (const note of notesToPlay) {
        const instrument = instrumentsRef.current.get(note.versionId);
        if (instrument) schedule(note, instrument, playbackStartRef.current, offsetRef.current);
      }
      playingRef.current = true;
      setPlaying(true);
      animationRef.current = window.requestAnimationFrame(animate);
    } catch (caught) {
      if (generation !== playbackGenerationRef.current) return;
      playbackIntentRef.current = false;
      playingRef.current = false;
      setLoadingAudio(false);
      setPlaying(false);
      setError(caught instanceof Error ? caught.message : "Could not start MIDI playback");
    }
  }

  function pause() {
    const current = sourcePosition();
    playbackGenerationRef.current += 1;
    playbackIntentRef.current = false;
    playingRef.current = false;
    if (restartTimerRef.current !== null) {
      window.clearTimeout(restartTimerRef.current);
      restartTimerRef.current = null;
    }
    offsetRef.current = current;
    setPosition(offsetRef.current);
    cancelAudio();
    setPlaying(false);
  }

  const pauseRef = useRef(pause);
  pauseRef.current = pause;
  const giveWayRef = useRef(() => {
    if (playbackIntentRef.current) pauseRef.current();
  });
  useEffect(() => {
    if (silenced && playbackIntentRef.current) pauseRef.current();
  }, [silenced]);

  function stop() {
    pause();
    offsetRef.current = 0;
    setPosition(0);
  }

  async function runTrackAction(action: () => Promise<void>) {
    stop();
    setTrackMenuOpen(false);
    setTrackActionBusy(true);
    try {
      await action();
    } finally {
      setTrackActionBusy(false);
    }
  }

  function seek(next: number) {
    const resume = playbackIntentRef.current;
    if (resume) pause();
    offsetRef.current = Math.max(0, Math.min(durationRef.current, next));
    setPosition(offsetRef.current);
    if (resume) queuePlaybackRestart();
  }

  function changePlayback(nextTranspose: number) {
    const resume = playbackIntentRef.current;
    const current = sourcePosition();
    playbackGenerationRef.current += 1;
    playingRef.current = false;
    cancelAudio();
    offsetRef.current = current;
    setPosition(current);
    transposeRef.current = nextTranspose;
    setSemitones(nextTranspose);
    setPlaying(false);
    playbackIntentRef.current = resume;
    if (resume) queuePlaybackRestart();
  }

  function toggleTrack(id: string) {
    const resume = playbackIntentRef.current;
    const current = sourcePosition();
    playbackGenerationRef.current += 1;
    playingRef.current = false;
    if (resume) cancelAudio();
    const next = new Set(selectedRef.current);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    selectedRef.current = next;
    setSelected(new Set(next));
    offsetRef.current = current;
    setPosition(current);
    setPlaying(false);
    playbackIntentRef.current = resume && audibleTrackIds().size > 0;
    if (playbackIntentRef.current) queuePlaybackRestart();
  }

  function toggleTrackState(
    id: string,
    ref: React.MutableRefObject<Set<string>>,
    setter: React.Dispatch<React.SetStateAction<Set<string>>>,
  ) {
    const resume = playbackIntentRef.current;
    const current = sourcePosition();
    playbackGenerationRef.current += 1;
    playingRef.current = false;
    if (resume) cancelAudio();
    const next = new Set(ref.current);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    ref.current = next;
    setter(new Set(next));
    offsetRef.current = current;
    setPosition(current);
    setPlaying(false);
    playbackIntentRef.current = resume && audibleTrackIds().size > 0;
    if (playbackIntentRef.current) queuePlaybackRestart();
  }

  function queuePlaybackRestart() {
    if (restartTimerRef.current !== null) window.clearTimeout(restartTimerRef.current);
    restartTimerRef.current = window.setTimeout(() => {
      restartTimerRef.current = null;
      void play(false);
    }, backingRef.current.size > 0 ? 140 : 0);
  }

  const recordingSignature = recordings.map((track) => track.id).join("|");
  useEffect(() => {
    const valid = new Set(recordingSignature.split("|"));
    const kept = new Map([...backingRef.current].filter(([id]) => valid.has(id)));
    if (kept.size !== backingRef.current.size) {
      backingRef.current = kept;
      setBacking(kept);
    }
    const song = new SongAudio(recordingsRef.current, {
      freshUrl: async (id) => (await freshUrlRef.current?.(id)) ?? null,
      askRendition,
      onPreparing: setPreparing,
      onInterrupted: () => pauseRef.current(),
      onError: (caught) => setError(caught.message),
    });
    songRef.current = song;
    return () => {
      if (playbackIntentRef.current && withRecordingRef.current) pauseRef.current();
      song.close();
      songRef.current = null;
    };
  }, [askRendition, recordingSignature]);

  const focusedVersion = tracks.find((track) => track.versionId === focusedId)?.versionId ?? tracks[0]?.versionId;
  const songSemitones = timeline?.semitones ?? 0;
  const songSemitonesRef = useRef(songSemitones);
  useEffect(() => {
    if (!focusedVersion) return;
    let cancelled = false;
    apiFetch<Timeline>(`/v1/score-versions/${focusedVersion}/timeline`, {}, true)
      .then((loaded) => {
        if (!cancelled) setTimeline(loaded);
      })
      .catch(() => undefined); // Sin compases se toca igual, sin la entrada.
    return () => {
      cancelled = true;
    };
  }, [focusedVersion]);

  /** Sigue por donde iba con lo que se acaba de elegir. */
  function carryOn() {
    if (!playbackIntentRef.current) return;
    const current = sourcePosition();
    playbackGenerationRef.current += 1;
    playingRef.current = false;
    cancelAudio();
    offsetRef.current = current;
    queuePlaybackRestart();
  }
  const carryOnRef = useRef(carryOn);
  carryOnRef.current = carryOn;
  useEffect(() => {
    if (songSemitonesRef.current === songSemitones) return;
    songSemitonesRef.current = songSemitones;
    if (withRecordingRef.current) carryOnRef.current();
  }, [songSemitones]);

  function keepTempo(next: number) {
    tempoRef.current = next;
    setTempo(next);
    onTempoChange?.(next);
  }

  function changeTempo(next: number) {
    keepTempo(next);
    window.clearTimeout(tempoTimerRef.current);
    if (backingRef.current.size === 0) carryOn();
    else tempoTimerRef.current = window.setTimeout(() => void applyTempoRef.current(), TEMPO_SETTLE_MS);
  }

  /** Sigue como estaba hasta tener la grabación a la velocidad nueva; entonces cambia todo a la vez. */
  async function applyTempo() {
    const song = songRef.current;
    const wanted = tempoRef.current;
    if (!song || backingRef.current.size === 0) return;
    const change = { semitones: songSemitonesRef.current + transposeRef.current, tempo: wanted };
    try {
      if (!playbackIntentRef.current) {
        song.setMix(backingRef.current);
        await song.setRendition(change);
        song.prepare();
      } else if (await song.ready(change)) {
        carryOnRef.current();
      }
    } catch (caught) {
      if (songRef.current !== song || tempoRef.current !== wanted) return;
      if (playbackIntentRef.current) pause();
      setError(caught instanceof Error ? caught.message : "Could not change the tempo");
    }
  }
  const applyTempoRef = useRef(applyTempo);
  applyTempoRef.current = applyTempo;

  function changeNotes(on: boolean) {
    if (notesOnRef.current === on) return;
    notesOnRef.current = on;
    setNotesOn(on);
    if (on || backingRef.current.size > 0) carryOn();
    else if (playbackIntentRef.current) pause();
  }

  function chooseRecording(track: PlayAlongTrack) {
    const before = backingRef.current.size > 0;
    const next = toggleRecording(backingRef.current, recordings, track);
    backingRef.current = next;
    setBacking(next);
    if (timeline) setHeardFrom(barAt(timeline, sourcePosition() + 0.01));
    if (before && next.size > 0) {
      songRef.current?.setMix(next);
      return;
    }
    // Al poner la grabación calla el sintetizador: tu parte la tocas tú. Al quitarla, vuelve.
    notesOnRef.current = next.size === 0;
    setNotesOn(notesOnRef.current);
    if (next.size > 0 && tempoRef.current < RECORDING_TEMPO_MIN) keepTempo(RECORDING_TEMPO_MIN);
    carryOn();
  }

  const positionBar = timeline ? barAt(timeline, position + 0.01) : 0;
  useEffect(() => {
    if (!playing) setHeardFrom(positionBar);
  }, [playing, positionBar]);
  const entry =
    notesOn || !timeline ? null : lateEntry(timeline, waveforms, recordings, backing, Math.min(heardFrom, timeline.bars.length - 1));

  const focusedTrack = useMemo(
    () => tracks.find((track) => track.versionId === focusedId) ?? tracks[0],
    [focusedId, tracks],
  );
  const focusedNotes = useMemo(
    () => (focusedTrack ? eventsByTrack[focusedTrack.versionId] ?? [] : []),
    [eventsByTrack, focusedTrack],
  );
  const pianoRange = useMemo(() => {
    if (fullKeyboard || focusedNotes.length === 0) return { min: PIANO_MIN, max: PIANO_MAX };
    const pitches = focusedNotes.map((note) => transpose(note.pitch, semitones));
    return {
      min: Math.max(PIANO_MIN, Math.min(...pitches) - 5),
      max: Math.min(PIANO_MAX, Math.max(...pitches) + 5),
    };
  }, [focusedNotes, fullKeyboard, semitones]);
  const visiblePianoPitches = PIANO_PITCHES.filter(
    (pitch) => pitch >= pianoRange.min && pitch <= pianoRange.max,
  );
  const visibleWhitePitches = visiblePianoPitches.filter((pitch) => WHITE_CLASSES.has(pitch % 12));
  const focusedView = focusedTrack ? views[focusedTrack.versionId] ?? defaultView(focusedTrack.instrument) : "score";
  const visible = focusedNotes.filter(
    (note) => note.start + note.duration >= position - VISUAL_PAST && note.start <= position + VISUAL_WINDOW - VISUAL_PAST,
  );
  const active = focusedNotes.filter(
    (note) => note.start <= position + 0.04 && note.start + note.duration > position,
  );
  const pianoHandAssignments = useMemo(
    () =>
      assignPianoHands(
        focusedNotes.map((note) => ({
          id: note.id,
          pitch: note.pitch,
          startSeconds: note.start,
          durationSeconds: note.duration,
        })),
      ),
    [focusedNotes],
  );
  const pianoVisible = focusedNotes.filter(
    (note) =>
      note.start + note.duration >= position - PIANO_RENDER_BUFFER &&
      note.start <= position + PIANO_LOOKAHEAD + PIANO_RENDER_BUFFER,
  );
  const activePianoHands = useMemo(() => {
    const result = new Map<number, Set<PianoHand>>();
    for (const note of active) {
      const pitch = transpose(note.pitch, semitones);
      const hand = pianoHandAssignments.get(note.id) ?? (note.pitch < 60 ? "left" : "right");
      const hands = result.get(pitch) ?? new Set<PianoHand>();
      hands.add(hand);
      result.set(pitch, hands);
    }
    return result;
  }, [active, pianoHandAssignments, semitones]);

  function activePianoKeyClass(pitch: number): string {
    const hands = activePianoHands.get(pitch);
    if (!hands) return "";
    if (hands.size > 1) return "is-active hand-both";
    return `is-active hand-${hands.has("left") ? "left" : "right"}`;
  }

  function activePianoKeyLabel(pitch: number): string {
    const hands = activePianoHands.get(pitch);
    if (!hands) return "";
    if (hands.size > 1) return ", active with both hands";
    return `, active with the ${hands.has("left") ? "left" : "right"} hand`;
  }

  if (tracks.length === 0) return <div className="studio-empty">There are no scores yet.</div>;

  return (
    <div className={`midi-studio ${performanceMode ? "is-performance" : ""}`}>
      <div className="transport-bar midi-transport">
        <div className="midi-transport-primary">
          <button className="transport-main" type="button" onClick={playing ? pause : () => void play()} disabled={loadingEvents || loadingAudio} aria-label={playing ? "Pause MIDI" : "Play MIDI"}>
            {playing ? "❚❚" : "▶"}
          </button>
          <button className="transport-icon" type="button" onClick={stop} aria-label="Stop MIDI and return to the beginning">■</button>
          <output className="transport-time">{formatTime(position)}</output>
          <input
            className="transport-seek"
            type="range"
            min={0}
            max={Math.max(0.01, duration)}
            step={0.02}
            value={Math.min(position, duration)}
            aria-label="MIDI position"
            onChange={(event) => seek(Number(event.target.value))}
          />
          <span className="transport-duration">{formatTime(duration)}</span>
          <button type="button" className="midi-settings-toggle" aria-expanded={settingsOpen} onClick={() => setSettingsOpen((open) => !open)}>Settings</button>
        </div>
        <div className={`midi-transport-settings ${settingsOpen ? "is-open" : ""}`}>
          <label className="transport-tone"><span>Pitch</span>
            <input aria-label="MIDI pitch shift in semitones" type="range" min={-6} max={6} value={semitones} onChange={(event) => changePlayback(Number(event.target.value))} />
            <output>{semitones > 0 ? `+${semitones}` : semitones}</output>
          </label>
        </div>
      </div>

      <div className="midi-backing">
        <TempoControl
          tempo={tempo}
          min={backing.size > 0 ? RECORDING_TEMPO_MIN : NOTES_TEMPO_MIN}
          timeline={timeline}
          onChange={changeTempo}
        />
        {recordings.length > 0 && <>
          <span>Play with</span>
          <div className="play-along-tracks" role="group" aria-label="What you hear">
            <button type="button" aria-pressed={notesOn} className={notesOn ? "is-on" : ""} onClick={() => changeNotes(!notesOn)}>
              ♪ Synth notes
            </button>
            {recordings.map((track) => (
              <button
                key={track.id}
                type="button"
                aria-pressed={backing.has(track.id)}
                className={backing.has(track.id) ? "is-on" : ""}
                onClick={() => chooseRecording(track)}
              >
                <i style={{ background: track.color }} />
                {trackName(track)}
              </button>
            ))}
          </div>
          {preparing && (
            <p className="is-preparing" role="status">Preparing the recording {tempo === 100 ? "in this key" : "at this tempo"}. It only takes a while the first time.</p>
          )}
          {timeline && entry && positionBar < entry.bar && (
            <p role="status">
              <span>{entry.text}</span>
              <button type="button" onClick={() => seek(barStart(timeline.bars[entry.bar]))}>Go to bar {entry.bar + 1}</button>
            </p>
          )}
        </>}
      </div>

      <div className="midi-workbench">
        <aside className="midi-track-rack">
          <div className="rack-heading"><span>TRACKS</span><b>{selected.size}/{tracks.length}</b></div>
          {tracks.map((track, index) => (
            <div
              key={track.versionId}
              className={`midi-rack-track ${focusedTrack?.versionId === track.versionId ? "is-focused" : ""}`}
              onClick={() => setFocusedId(track.versionId)}
            >
              <div className="midi-rack-identity"><strong>{track.label}</strong><small>{track.nEvents} notes</small></div>
              <MidiTrackStateControls
                label={track.label}
                color={`hsl(${(index * 67 + 174) % 360} 72% 55%)`}
                selected={selected.has(track.versionId)}
                muted={muted.has(track.versionId)}
                solo={solo.has(track.versionId)}
                onToggleSelected={() => toggleTrack(track.versionId)}
                onToggleMuted={() => toggleTrackState(track.versionId, mutedRef, setMuted)}
                onToggleSolo={() => toggleTrackState(track.versionId, soloRef, setSolo)}
              />
              <select
                value={views[track.versionId] ?? defaultView(track.instrument)}
                aria-label={`${track.label} visualization`}
                onClick={(event) => event.stopPropagation()}
                onChange={(event) => setViews((current) => ({ ...current, [track.versionId]: event.target.value as MidiView }))}
              >
                {(Object.keys(VIEW_LABELS) as MidiView[]).map((view) => <option key={view} value={view}>{VIEW_LABELS[view]}</option>)}
              </select>
            </div>
          ))}
        </aside>

        <div className="midi-track-chips" aria-label="MIDI tracks">
          {tracks.map((track, index) => (
            <div key={track.versionId} className={`midi-track-chip ${focusedTrack?.versionId === track.versionId ? "is-focused" : ""}`}>
              <MidiTrackStateControls
                label={track.label}
                color={`hsl(${(index * 67 + 174) % 360} 72% 55%)`}
                selected={selected.has(track.versionId)}
                muted={muted.has(track.versionId)}
                solo={solo.has(track.versionId)}
                onToggleSelected={() => toggleTrack(track.versionId)}
                onToggleMuted={() => toggleTrackState(track.versionId, mutedRef, setMuted)}
                onToggleSolo={() => toggleTrackState(track.versionId, soloRef, setSolo)}
              />
              <button className="midi-track-focus" type="button" onClick={() => setFocusedId(track.versionId)} aria-pressed={focusedTrack?.versionId === track.versionId}>{track.label}</button>
            </div>
          ))}
        </div>

        <section className="midi-visual-stage">
          {count !== null && <b className="midi-count" aria-hidden="true">{count}</b>}
          <header>
            <div><span>{focusedTrack?.label}</span><strong>{VIEW_LABELS[focusedView]}</strong></div>
            {focusedTrack && (
              <div className="midi-shortcuts">
                {onPlayAlong && <button type="button" className="is-main" onClick={() => onPlayAlong(focusedTrack, semitones)}>▶ Play along</button>}
                {focusedTrack.isArrangement
                  ? onChangeVersion && <button type="button" onClick={() => onChangeVersion(focusedTrack)}>Change</button>
                  : onMakePiano && <button type="button" onClick={onMakePiano}>Piano version</button>}
              </div>
            )}
            {trackMenuOpen && <button type="button" className="midi-actions-scrim" aria-label="Close MIDI options" onClick={() => setTrackMenuOpen(false)} />}
            <div className={`midi-focused-actions ${trackMenuOpen ? "is-open" : ""}`}>
              <button type="button" className="midi-track-options-button" aria-expanded={trackMenuOpen} onClick={() => setTrackMenuOpen((open) => !open)}>Options</button>
              <div ref={trackSheetRef} className="midi-focused-actions-body" role={trackMenuOpen ? "dialog" : undefined} aria-modal={trackMenuOpen || undefined} aria-label={trackMenuOpen ? `${focusedTrack?.label} options` : undefined}>
                <header className="midi-mobile-actions-heading"><strong>{focusedTrack?.label}</strong><button type="button" onClick={() => setTrackMenuOpen(false)} aria-label="Close options">×</button></header>
                <label className="midi-mobile-view-select">Visualization
                  <select
                    value={focusedView}
                    aria-label={`${focusedTrack?.label} visualization`}
                    onChange={(event) => focusedTrack && setViews((current) => ({ ...current, [focusedTrack.versionId]: event.target.value as MidiView }))}
                  >
                    {(Object.keys(VIEW_LABELS) as MidiView[]).map((view) => <option key={view} value={view}>{VIEW_LABELS[view]}</option>)}
                  </select>
                </label>
                {focusedView === "piano_roll" && <label className="midi-keyboard-range"><input type="checkbox" checked={fullKeyboard} onChange={(event) => setFullKeyboard(event.target.checked)} /> Show all 88 keys</label>}
                <button type="button" className="midi-performance-toggle" aria-pressed={performanceMode} onClick={() => { setPerformanceMode((enabled) => !enabled); setTrackMenuOpen(false); }}>{performanceMode ? "Exit performance mode" : "Performance mode"}</button>
                {focusedTrack && (
                  <div className="midi-track-management">
                    <label>
                      <span>MIDI instrument</span>
                      <select
                        value={focusedTrack.instrument}
                        aria-label={`${focusedTrack.label} MIDI instrument`}
                        title="Changes the playback sound and the instrument assigned to MIDI exports"
                        disabled={trackActionBusy}
                        onChange={(event) => {
                          const instrument = event.target.value;
                          if (onAssignInstrument) void runTrackAction(() => onAssignInstrument(focusedTrack, instrument));
                        }}
                      >
                        {significantMidiInstrumentOptions(focusedTrack.instrument).map(([value, label]) => (
                          <option key={value} value={value}>{label}</option>
                        ))}
                      </select>
                    </label>
                    <button
                      type="button"
                      className="midi-icon-action"
                      aria-label="Rename"
                      title="Rename track"
                      disabled={trackActionBusy || !onRenameTrack}
                      onClick={() => onRenameTrack && void runTrackAction(() => onRenameTrack(focusedTrack))}
                    >
                      <svg viewBox="0 0 24 24" aria-hidden="true">
                        <path d="M4 20h4l11-11-4-4L4 16v4Z" />
                        <path d="m13.5 6.5 4 4" />
                      </svg>
                      <span>Rename</span>
                    </button>
                    <button
                      type="button"
                      className="midi-icon-action is-danger"
                      aria-label="Delete"
                      title="Delete track"
                      disabled={trackActionBusy || !onDeleteTrack}
                      onClick={() => onDeleteTrack && void runTrackAction(() => onDeleteTrack(focusedTrack))}
                    >
                      <svg viewBox="0 0 24 24" aria-hidden="true">
                        <path d="M4 7h16" />
                        <path d="M9 7V4h6v3" />
                        <path d="m6 7 1 13h10l1-13" />
                        <path d="M10 11v5M14 11v5" />
                      </svg>
                      <span>Delete</span>
                    </button>
                  </div>
                )}
                {focusedTrack && <PianoKeyboardPlayer versionId={focusedTrack.versionId} instrument={focusedTrack.instrument} semitones={semitones} quantized={focusedTrack.isArrangement} exportsOnly />}
              </div>
            </div>
          </header>
          {loadingEvents ? (
            <div className="studio-empty">Loading the notes…</div>
          ) : focusedView === "piano_roll" ? (
            <div className="studio-vertical-piano">
              <div className="studio-piano-hand-legend" aria-label="Hand colors">
                <span className="hand-left"><i />Left</span>
                <span className="hand-right"><i />Right</span>
                <small>Next {PIANO_LOOKAHEAD} s</small>
              </div>
              <div className="vertical-piano-roll" aria-label="Descending vertical piano roll">
                <div className="vertical-roll-grid" />
                <div ref={pianoNotesLayerRef} className="vertical-piano-notes-layer">
                  {pianoVisible.map((note) => {
                    const pitch = transpose(note.pitch, semitones);
                    const geometry = pianoGeometryForRange(pitch, pianoRange.min, pianoRange.max);
                    if (!geometry) return null;
                    const hand = pianoHandAssignments.get(note.id) ?? (note.pitch < 60 ? "left" : "right");
                    const visibleStart = Math.max(position - PIANO_RENDER_BUFFER, note.start);
                    const visibleEnd = Math.min(
                      position + PIANO_LOOKAHEAD + PIANO_RENDER_BUFFER,
                      note.start + note.duration,
                    );
                    const bottom = ((visibleStart - position) / PIANO_LOOKAHEAD) * 100;
                    const height = Math.max(
                      1.8,
                      ((visibleEnd - visibleStart) / PIANO_LOOKAHEAD) * 100,
                    );
                    return (
                      <i
                        key={note.id}
                        className={`vertical-piano-note hand-${hand} ${active.includes(note) ? "is-active" : ""}`}
                        style={{
                          left: `${geometry.left + geometry.width * 0.12}%`,
                          width: `${geometry.width * 0.76}%`,
                          bottom: `${bottom}%`,
                          height: `${height}%`,
                          opacity: 0.58 + (note.velocity / 127) * 0.42,
                        }}
                        title={`${midiName(pitch)} · ${hand === "left" ? "left" : "right"} hand`}
                      />
                    );
                  })}
                </div>
                <b className="vertical-roll-now" />
              </div>
              <div className="studio-live-keyboard" aria-label={fullKeyboard ? "88-key piano keyboard" : "Active piano keyboard range"}>
                {visibleWhitePitches.map((pitch) => {
                  const geometry = pianoGeometryForRange(pitch, pianoRange.min, pianoRange.max)!;
                  return (
                    <i
                      key={pitch}
                      className={`studio-piano-key white ${activePianoKeyClass(pitch)}`}
                      style={{ left: `${geometry.left}%`, width: `${geometry.width}%` }}
                      aria-label={`${midiName(pitch)}${activePianoKeyLabel(pitch)}`}
                    >
                      {pitch % 12 === 0 && <span>{midiName(pitch)}</span>}
                    </i>
                  );
                })}
                {visiblePianoPitches.filter((pitch) => !WHITE_CLASSES.has(pitch % 12)).map((pitch) => {
                  const geometry = pianoGeometryForRange(pitch, pianoRange.min, pianoRange.max)!;
                  return (
                    <i
                      key={pitch}
                      className={`studio-piano-key black ${activePianoKeyClass(pitch)}`}
                      style={{ left: `${geometry.left}%`, width: `${geometry.width}%` }}
                      aria-label={`${midiName(pitch)}${activePianoKeyLabel(pitch)}`}
                    />
                  );
                })}
              </div>
            </div>
          ) : focusedView === "tablature" ? (
            <div className="studio-tablature">
              <span className="tab-clef">TAB</span>
              {stringSetup(focusedTrack?.instrument ?? "guitar").map((_, index) => <i key={index} style={{ top: `${((index + 1) / (stringSetup(focusedTrack?.instrument ?? "guitar").length + 1)) * 100}%` }} />)}
              {visible.map((note) => {
                const tab = tablatureFor(note);
                const strings = stringSetup(note.instrument).length;
                return <b key={note.id} className={active.includes(note) ? "is-active" : ""} style={{ left: `${((note.start - position + VISUAL_PAST) / VISUAL_WINDOW) * 100}%`, top: `${(tab.string / (strings + 1)) * 100}%` }}>{tab.fret}</b>;
              })}
              <em className="visual-playhead" style={{ left: `${(VISUAL_PAST / VISUAL_WINDOW) * 100}%` }} />
            </div>
          ) : focusedView === "drum_kit" ? (
            <DrumKitVisual
              activeDrums={new Set(active.flatMap((note) => note.drumClass ? [note.drumClass] : []))}
            />
          ) : (
            <div className="studio-score-view">
              <span className="score-clef">𝄞</span>
              {[0, 1, 2, 3, 4].map((line) => <i key={line} style={{ top: `${28 + line * 11}%` }} />)}
              {visible.map((note) => {
                const pitch = transpose(note.pitch, semitones);
                return <b key={note.id} className={active.includes(note) ? "is-active" : ""} style={{ left: `${((note.start - position + VISUAL_PAST) / VISUAL_WINDOW) * 100}%`, bottom: `${18 + Math.max(0, Math.min(64, (pitch - 48) * 2.1))}%` }} />;
              })}
              <em className="visual-playhead" style={{ left: `${(VISUAL_PAST / VISUAL_WINDOW) * 100}%` }} />
            </div>
          )}
          <footer>
            <span>{active.length ? active.map((note) => note.drumClass ? DRUMS[note.drumClass]?.label : midiName(transpose(note.pitch, semitones))).join(" · ") : "—"}</span>
            <small>{loadingAudio ? "Loading sampled instruments…" : `${selectedNotes.length} notes in the mix`}</small>
          </footer>
        </section>
      </div>
      {error && <p className="studio-inline-error">{error}</p>}
    </div>
  );
}
