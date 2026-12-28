"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { Smplr } from "smplr";
import { apiFetch } from "../lib/api";
import { downloadScorePdf, exportFilename, saveFile } from "../lib/engraving";
import type { MusicalEvent } from "../lib/score";

interface Props {
  versionId: string;
  instrument: string;
  exportsOnly?: boolean;
  /** Tono elegido en el estudio; sin él vale el del propio reproductor. */
  semitones?: number;
  /** Un arreglo se escribe en pulsos exactos: su MIDI es el de la partitura. */
  quantized?: boolean;
}

export interface PianoHandNote {
  id: string;
  pitch: number;
  startSeconds: number;
  durationSeconds: number;
}

interface PianoNote extends PianoHandNote {
  velocity: number;
  drumSample?: string;
}

export type PianoHand = "left" | "right";

interface HandCandidate {
  left: PianoHandNote[];
  right: PianoHandNote[];
  leftCenter: number | null;
  rightCenter: number | null;
  localCost: number;
}

interface HandPathState {
  cost: number;
  previousIndex: number;
  leftCenter: number;
  rightCenter: number;
}

interface ExportResponse {
  download_url: string | null;
}

interface KeyGeometry {
  left: number;
  width: number;
  white: boolean;
}

const PIANO_MIN = 21;
const PIANO_MAX = 108;
const LOOKAHEAD_SECONDS = 6;
const CHORD_WINDOW_SECONDS = 0.09;
const DEFAULT_LEFT_CENTER = 50;
const DEFAULT_RIGHT_CENTER = 70;
const WHITE_CLASSES = new Set([0, 2, 4, 5, 7, 9, 11]);
const NOTE_NAMES = ["C", "C♯", "D", "E♭", "E", "F", "F♯", "G", "A♭", "A", "B♭", "B"];
const SOUNDFONT_INSTRUMENTS: Record<string, { preset: string; label: string }> = {
  piano: { preset: "acoustic_grand_piano", label: "Acoustic piano" },
  acoustic_piano: { preset: "acoustic_grand_piano", label: "Acoustic piano" },
  electric_piano: { preset: "electric_piano_1", label: "Electric piano" },
  chromatic_percussion: { preset: "vibraphone", label: "Chromatic percussion" },
  organ: { preset: "church_organ", label: "Organ" },
  guitar: { preset: "acoustic_guitar_steel", label: "Acoustic guitar" },
  acoustic_guitar: { preset: "acoustic_guitar_steel", label: "Acoustic guitar" },
  clean_electric_guitar: { preset: "electric_guitar_clean", label: "Electric guitar" },
  distorted_electric_guitar: { preset: "distortion_guitar", label: "Distorted guitar" },
  bass: { preset: "acoustic_bass", label: "Acoustic bass" },
  acoustic_bass: { preset: "acoustic_bass", label: "Acoustic bass" },
  electric_bass: { preset: "electric_bass_finger", label: "Electric bass" },
  violin: { preset: "violin", label: "Violin" },
  viola: { preset: "viola", label: "Viola" },
  cello: { preset: "cello", label: "Cello" },
  contrabass: { preset: "contrabass", label: "Contrabass" },
  orchestral_harp: { preset: "orchestral_harp", label: "Orchestral harp" },
  timpani: { preset: "timpani", label: "Timpani" },
  string_ensemble: { preset: "string_ensemble_1", label: "String ensemble" },
  synth_strings: { preset: "synth_strings_1", label: "Synth strings" },
  voice: { preset: "clarinet", label: "Clarinet (voice)" },
  vocals: { preset: "clarinet", label: "Clarinet (voice)" },
  orchestra_hit: { preset: "orchestra_hit", label: "Orchestra hit" },
  trumpet: { preset: "trumpet", label: "Trumpet" },
  trombone: { preset: "trombone", label: "Trombone" },
  tuba: { preset: "tuba", label: "Tuba" },
  french_horn: { preset: "french_horn", label: "French horn" },
  brass_section: { preset: "brass_section", label: "Brass section" },
  soprano_sax: { preset: "soprano_sax", label: "Soprano sax" },
  alto_sax: { preset: "alto_sax", label: "Alto sax" },
  tenor_sax: { preset: "tenor_sax", label: "Tenor sax" },
  baritone_sax: { preset: "baritone_sax", label: "Baritone sax" },
  oboe: { preset: "oboe", label: "Oboe" },
  english_horn: { preset: "english_horn", label: "English horn" },
  bassoon: { preset: "bassoon", label: "Bassoon" },
  clarinet: { preset: "clarinet", label: "Clarinet" },
  flutes: { preset: "flute", label: "Flute" },
  synth_lead: { preset: "lead_1_square", label: "Synth lead" },
  synth_pad: { preset: "pad_2_warm", label: "Synth pad" },
};

const DRUM_VISUALS: Record<string, { pitch: number; sample: string }> = {
  kick: { pitch: 36, sample: "kick" },
  snare: { pitch: 38, sample: "snare" },
  hihat_closed: { pitch: 42, sample: "hihat-close" },
  hihat_open: { pitch: 46, sample: "hihat-open" },
  tom_low: { pitch: 45, sample: "tom-low" },
  tom_mid: { pitch: 47, sample: "mid-tom" },
  tom_high: { pitch: 50, sample: "tom-hi" },
  crash: { pitch: 49, sample: "cymbal" },
  ride: { pitch: 51, sample: "cymbal" },
};

const PIANO_PITCHES = Array.from(
  { length: PIANO_MAX - PIANO_MIN + 1 },
  (_, index) => PIANO_MIN + index,
);
const WHITE_PITCHES = PIANO_PITCHES.filter((pitch) => WHITE_CLASSES.has(pitch % 12));

function geometryForPitch(pitch: number): KeyGeometry | null {
  if (pitch < PIANO_MIN || pitch > PIANO_MAX) return null;
  const whiteBefore = WHITE_PITCHES.filter((candidate) => candidate < pitch).length;
  const whiteWidth = 100 / WHITE_PITCHES.length;
  const white = WHITE_CLASSES.has(pitch % 12);
  if (white) return { left: whiteBefore * whiteWidth, width: whiteWidth, white };
  const width = whiteWidth * 0.62;
  return { left: whiteBefore * whiteWidth - width / 2, width, white };
}

function transposePitch(pitch: number, semitones: number): number {
  return Math.max(0, Math.min(127, pitch + semitones));
}

function noteName(pitch: number): string {
  return `${NOTE_NAMES[pitch % 12]}${Math.floor(pitch / 12) - 1}`;
}

function formatTime(seconds: number): string {
  if (!Number.isFinite(seconds)) return "0:00";
  const total = Math.max(0, Math.round(seconds));
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`;
}

function centerPitch(notes: PianoHandNote[]): number | null {
  if (notes.length === 0) return null;
  const pitches = notes.map((note) => note.pitch).sort((left, right) => left - right);
  const middle = Math.floor(pitches.length / 2);
  return pitches.length % 2 === 0
    ? (pitches[middle - 1] + pitches[middle]) / 2
    : pitches[middle];
}

function handSpanCost(notes: PianoHandNote[]): number {
  if (notes.length < 2) return 0;
  const pitches = notes.map((note) => note.pitch);
  const excess = Math.max(0, Math.max(...pitches) - Math.min(...pitches) - 12);
  return excess * excess * 0.7;
}

function handCandidateCost(left: PianoHandNote[], right: PianoHandNote[]): number {
  let cost = handSpanCost(left) + handSpanCost(right);

  for (const note of left) {
    const highRegister = Math.max(0, note.pitch - 67);
    cost += highRegister * highRegister * 0.12;
  }
  for (const note of right) {
    const lowRegister = Math.max(0, 53 - note.pitch);
    cost += lowRegister * lowRegister * 0.12;
  }

  const allNotes = [...left, ...right];
  if (left.length === 0 && allNotes.length > 0) {
    const lowRegister = Math.max(0, 58 - Math.min(...allNotes.map((note) => note.pitch)));
    cost += lowRegister * lowRegister * 0.18 + Math.max(0, right.length - 5) * 2;
  }
  if (right.length === 0 && allNotes.length > 0) {
    const highRegister = Math.max(0, Math.max(...allNotes.map((note) => note.pitch)) - 62);
    cost += highRegister * highRegister * 0.18 + Math.max(0, left.length - 5) * 2;
  }

  if (left.length > 0 && right.length > 0) {
    const leftTop = Math.max(...left.map((note) => note.pitch));
    const rightBottom = Math.min(...right.map((note) => note.pitch));
    cost += Math.max(0, 3 - (rightBottom - leftTop)) * 0.35;
  }
  return cost;
}

function movementCost(previous: number, next: number | null): number {
  if (next === null) return 0;
  const distance = Math.abs(next - previous);
  const largeJump = Math.max(0, distance - 12);
  return distance * 0.14 + largeJump * largeJump * 0.08;
}

function buildHandCandidates(notes: PianoHandNote[]): HandCandidate[] {
  const ordered = [...notes].sort((left, right) => left.pitch - right.pitch);
  const candidates: HandCandidate[] = [];
  for (let split = 0; split <= ordered.length; split += 1) {
    if (
      split > 0 &&
      split < ordered.length &&
      ordered[split - 1].pitch === ordered[split].pitch
    ) {
      continue;
    }
    const left = ordered.slice(0, split);
    const right = ordered.slice(split);
    candidates.push({
      left,
      right,
      leftCenter: centerPitch(left),
      rightCenter: centerPitch(right),
      localCost: handCandidateCost(left, right),
    });
  }
  return candidates;
}

export function assignPianoHands(notes: PianoHandNote[]): Map<string, PianoHand> {
  const assignments = new Map<string, PianoHand>();
  if (notes.length === 0) return assignments;

  const groups: PianoHandNote[][] = [];
  for (const note of [...notes].sort(
    (left, right) => left.startSeconds - right.startSeconds || left.pitch - right.pitch,
  )) {
    const current = groups.at(-1);
    if (
      current &&
      note.startSeconds - current[0].startSeconds <= CHORD_WINDOW_SECONDS
    ) {
      current.push(note);
    } else {
      groups.push([note]);
    }
  }

  const candidatesByGroup = groups.map(buildHandCandidates);
  const paths: HandPathState[][] = [];
  for (let groupIndex = 0; groupIndex < candidatesByGroup.length; groupIndex += 1) {
    const candidates = candidatesByGroup[groupIndex];
    if (groupIndex === 0) {
      paths.push(
        candidates.map((candidate) => ({
          cost:
            candidate.localCost +
            movementCost(DEFAULT_LEFT_CENTER, candidate.leftCenter) +
            movementCost(DEFAULT_RIGHT_CENTER, candidate.rightCenter),
          previousIndex: -1,
          leftCenter: candidate.leftCenter ?? DEFAULT_LEFT_CENTER,
          rightCenter: candidate.rightCenter ?? DEFAULT_RIGHT_CENTER,
        })),
      );
      continue;
    }

    const previousStates = paths[groupIndex - 1];
    paths.push(
      candidates.map((candidate) => {
        let bestCost = Number.POSITIVE_INFINITY;
        let bestPreviousIndex = 0;
        for (let previousIndex = 0; previousIndex < previousStates.length; previousIndex += 1) {
          const previous = previousStates[previousIndex];
          const cost =
            previous.cost +
            candidate.localCost +
            movementCost(previous.leftCenter, candidate.leftCenter) +
            movementCost(previous.rightCenter, candidate.rightCenter);
          if (cost < bestCost) {
            bestCost = cost;
            bestPreviousIndex = previousIndex;
          }
        }
        const previous = previousStates[bestPreviousIndex];
        return {
          cost: bestCost,
          previousIndex: bestPreviousIndex,
          leftCenter: candidate.leftCenter ?? previous.leftCenter,
          rightCenter: candidate.rightCenter ?? previous.rightCenter,
        };
      }),
    );
  }

  const lastStates = paths.at(-1)!;
  let candidateIndex = lastStates.reduce(
    (best, state, index) => (state.cost < lastStates[best].cost ? index : best),
    0,
  );
  for (let groupIndex = groups.length - 1; groupIndex >= 0; groupIndex -= 1) {
    const candidate = candidatesByGroup[groupIndex][candidateIndex];
    for (const note of candidate.left) assignments.set(note.id, "left");
    for (const note of candidate.right) assignments.set(note.id, "right");
    candidateIndex = paths[groupIndex][candidateIndex].previousIndex;
  }
  return assignments;
}

export default function PianoKeyboardPlayer({ versionId, instrument, exportsOnly = false, semitones, quantized = false }: Props) {
  const playerIdRef = useRef(`${versionId}-keyboard`);
  const eventsRef = useRef<PianoNote[]>([]);
  const instrumentRef = useRef<Smplr | null>(null);
  const scheduledStopsRef = useRef<Array<(time?: number) => void>>([]);
  const audioContextRef = useRef<AudioContext | null>(null);
  const animationRef = useRef<number | null>(null);
  const playbackStartedAtRef = useRef(0);
  const playbackOffsetRef = useRef(0);
  const scheduledDivisorRef = useRef(1);
  const durationRef = useRef(0);
  const speedDivisorRef = useRef(1);
  const transposeRef = useRef(0);
  const lastUiPositionRef = useRef(-1);
  const visualScrollRef = useRef<HTMLDivElement>(null);
  const seekingRef = useRef(false);
  const resumeAfterSeekRef = useRef(false);

  const [expanded, setExpanded] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [loading, setLoading] = useState(false);
  const [playing, setPlaying] = useState(false);
  const [notes, setNotes] = useState<PianoNote[]>([]);
  const [position, setPosition] = useState(0);
  const [duration, setDuration] = useState(0);
  const [speedDivisor, setSpeedDivisor] = useState(1);
  const [transpose, setTranspose] = useState(0);
  const [sampleProgress, setSampleProgress] = useState<{ loaded: number; total: number } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [exporting, setExporting] = useState<"midi" | "pdf" | null>(null);
  const [exportError, setExportError] = useState<string | null>(null);

  const cancelScheduledAudio = useCallback(() => {
    if (animationRef.current !== null) {
      window.cancelAnimationFrame(animationRef.current);
      animationRef.current = null;
    }
    const stopAt = audioContextRef.current?.currentTime;
    for (const stop of scheduledStopsRef.current) {
      try {
        stop(stopAt);
      } catch {
        // La fuente muestreada puede haber terminado ya.
      }
    }
    scheduledStopsRef.current = [];
    if (instrumentRef.current) {
      instrumentRef.current.output.volume = 0;
      instrumentRef.current.stop();
    }
  }, []);

  useEffect(() => {
    const stopForAnotherPlayer = (event: Event) => {
      if ((event as CustomEvent<string>).detail === playerIdRef.current) return;
      cancelScheduledAudio();
      playbackOffsetRef.current = 0;
      setPosition(0);
      setPlaying(false);
    };
    window.addEventListener("mtt-midi-playback-start", stopForAnotherPlayer);
    return () => window.removeEventListener("mtt-midi-playback-start", stopForAnotherPlayer);
  }, [cancelScheduledAudio]);

  useEffect(
    () => () => {
      cancelScheduledAudio();
      instrumentRef.current?.dispose();
      audioContextRef.current?.close().catch(() => undefined);
    },
    [cancelScheduledAudio],
  );

  const loadPlayer = useCallback(async () => {
    if (loaded) return;
    setLoading(true);
    setSampleProgress(null);
    setError(null);
    let pendingInstrument: Smplr | null = null;
    try {
      const context = audioContextRef.current;
      if (!context) throw new Error("The audio engine is not available");
      const [payload, smplrModule] = await Promise.all([
        apiFetch<{ events: MusicalEvent[] }>(
          `/v1/score-versions/${versionId}/events`,
          {},
          true,
        ),
        import("smplr"),
      ]);
      const playable = payload.events
        .filter(
          (event) =>
            (event.type === "note" &&
              event.pitch_midi !== null &&
              event.pitch_midi !== undefined) ||
            (event.type === "drum_hit" && event.drum_class !== null),
        )
        .map((event) => {
          const drum = event.type === "drum_hit" ? DRUM_VISUALS[event.drum_class ?? ""] : undefined;
          return {
            id: event.id,
            pitch: drum?.pitch ?? (event.pitch_midi as number),
            startSeconds: Math.max(0, event.time_seconds),
            durationSeconds: Math.max(0.05, event.duration_seconds),
            velocity: Math.max(1, Math.min(127, event.velocity ?? 80)),
            drumSample: drum?.sample,
          };
        })
        .sort((left, right) => left.startSeconds - right.startSeconds || left.pitch - right.pitch);
      if (playable.length === 0) throw new Error("The track contains no notes for the keyboard");

      const onLoadProgress = (progress: { loaded: number; total: number }) =>
        setSampleProgress(progress);
      if (instrument === "drums") {
        pendingInstrument = smplrModule.DrumMachine(context, {
          instrument: "TR-808",
          volume: 104,
          onLoadProgress,
        });
      } else {
        const sound = SOUNDFONT_INSTRUMENTS[instrument] ?? SOUNDFONT_INSTRUMENTS.piano;
        pendingInstrument = smplrModule.Soundfont(context, {
          instrument: sound.preset,
          kit: "FluidR3_GM",
          volume: 108,
          onLoadProgress,
        });
      }
      instrumentRef.current = pendingInstrument;
      await pendingInstrument.ready;

      eventsRef.current = playable;
      setNotes(playable);
      const playbackDuration = Math.max(
        ...playable.map((note) => note.startSeconds + note.durationSeconds),
      );
      durationRef.current = playbackDuration;
      setDuration(playbackDuration);
      setLoaded(true);

      const pitches = playable.map((note) => note.pitch).sort((left, right) => left - right);
      const middlePitch = pitches[Math.floor(pitches.length / 2)];
      window.requestAnimationFrame(() => {
        const scroll = visualScrollRef.current;
        const geometry = geometryForPitch(middlePitch);
        if (scroll && geometry) {
          const center = ((geometry.left + geometry.width / 2) / 100) * scroll.scrollWidth;
          scroll.scrollLeft = Math.max(0, center - scroll.clientWidth / 2);
        }
      });
    } catch (caught) {
      pendingInstrument?.dispose();
      if (instrumentRef.current === pendingInstrument) instrumentRef.current = null;
      setError(caught instanceof Error ? caught.message : "Could not prepare the keyboard");
      throw caught;
    } finally {
      setLoading(false);
      setSampleProgress(null);
    }
  }, [instrument, loaded, versionId]);

  function currentSourcePosition(): number {
    const context = audioContextRef.current;
    if (!context) return playbackOffsetRef.current;
    const playedAudioSeconds = Math.max(0, context.currentTime - playbackStartedAtRef.current);
    return Math.min(
      durationRef.current,
      playbackOffsetRef.current + playedAudioSeconds / scheduledDivisorRef.current,
    );
  }

  function scheduleNote(
    note: PianoNote,
    playbackStart: number,
    offset: number,
    divisor: number,
    semitones: number,
  ) {
    const sampledInstrument = instrumentRef.current;
    if (!sampledInstrument) throw new Error("The sampled instrument is not loaded");
    const noteEnd = note.startSeconds + note.durationSeconds;
    if (noteEnd <= offset) return;
    const startsAt = playbackStart + Math.max(0, note.startSeconds - offset) * divisor;
    const remainingDuration = Math.max(
      0.05,
      (noteEnd - Math.max(offset, note.startSeconds)) * divisor,
    );
    const stop = sampledInstrument.start({
      note: note.drumSample ?? transposePitch(note.pitch, semitones),
      time: startsAt,
      duration: remainingDuration,
      velocity: note.velocity,
    });
    scheduledStopsRef.current.push(stop);
  }

  function animateKeyboard() {
    const elapsed = currentSourcePosition();
    if (elapsed - lastUiPositionRef.current >= 0.035 || elapsed >= durationRef.current) {
      setPosition(elapsed);
      lastUiPositionRef.current = elapsed;
    }
    if (elapsed >= durationRef.current) {
      cancelScheduledAudio();
      playbackOffsetRef.current = durationRef.current;
      setPlaying(false);
      return;
    }
    animationRef.current = window.requestAnimationFrame(animateKeyboard);
  }

  async function startPlayback(divisor: number, semitones: number) {
    setError(null);
    try {
      let context = audioContextRef.current;
      if (!context || context.state === "closed") {
        context = new AudioContext();
        audioContextRef.current = context;
      }
      await context.resume();
      if (!loaded) await loadPlayer();
      if (playbackOffsetRef.current >= durationRef.current - 0.01) {
        playbackOffsetRef.current = 0;
        setPosition(0);
      }
      cancelScheduledAudio();
      window.dispatchEvent(
        new CustomEvent<string>("mtt-midi-playback-start", { detail: playerIdRef.current }),
      );
      playbackStartedAtRef.current = context.currentTime + 0.06;
      scheduledDivisorRef.current = divisor;
      lastUiPositionRef.current = playbackOffsetRef.current - 1;
      if (instrumentRef.current) {
        instrumentRef.current.output.volume = instrument === "drums" ? 104 : 108;
      }
      for (const note of eventsRef.current) {
        scheduleNote(
          note,
          playbackStartedAtRef.current,
          playbackOffsetRef.current,
          divisor,
          semitones,
        );
      }
      setPlaying(true);
      animationRef.current = window.requestAnimationFrame(animateKeyboard);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Could not play the keyboard");
      setPlaying(false);
    }
  }

  async function play() {
    await startPlayback(speedDivisorRef.current, transposeRef.current);
  }

  function pause() {
    playbackOffsetRef.current = currentSourcePosition();
    setPosition(playbackOffsetRef.current);
    cancelScheduledAudio();
    setPlaying(false);
  }

  async function openAndPlay() {
    if (!audioContextRef.current || audioContextRef.current.state === "closed") {
      audioContextRef.current = new AudioContext();
    }
    void audioContextRef.current.resume();
    setExpanded(true);
    await new Promise<void>((resolve) => window.requestAnimationFrame(() => resolve()));
    await play();
  }

  function restart() {
    cancelScheduledAudio();
    playbackOffsetRef.current = 0;
    setPosition(0);
    setPlaying(false);
  }

  function beginSeek() {
    if (!loaded || seekingRef.current) return;
    seekingRef.current = true;
    resumeAfterSeekRef.current = playing;
    const current = playing ? currentSourcePosition() : playbackOffsetRef.current;
    cancelScheduledAudio();
    playbackOffsetRef.current = current;
    setPosition(current);
    setPlaying(false);
  }

  function updateSeek(nextPosition: number) {
    if (!loaded) return;
    if (!seekingRef.current) beginSeek();
    const next = Math.max(0, Math.min(durationRef.current, nextPosition));
    playbackOffsetRef.current = next;
    lastUiPositionRef.current = next;
    setPosition(next);
  }

  function commitSeek() {
    if (!seekingRef.current) return;
    seekingRef.current = false;
    const resume = resumeAfterSeekRef.current;
    resumeAfterSeekRef.current = false;
    if (resume && playbackOffsetRef.current < durationRef.current - 0.01) {
      window.setTimeout(
        () => void startPlayback(speedDivisorRef.current, transposeRef.current),
        0,
      );
    }
  }

  function changePlayback(nextDivisor: number, nextTranspose: number) {
    const divisor = Math.max(1, Math.min(5, nextDivisor));
    const semitones = Math.max(-6, Math.min(6, nextTranspose));
    const resume = playing;
    const offset = resume ? currentSourcePosition() : playbackOffsetRef.current;
    cancelScheduledAudio();
    playbackOffsetRef.current = offset;
    setPosition(offset);
    speedDivisorRef.current = divisor;
    transposeRef.current = semitones;
    setSpeedDivisor(divisor);
    setTranspose(semitones);
    setPlaying(false);
    if (resume) {
      window.setTimeout(() => void startPlayback(divisor, semitones), 0);
    }
  }

  const exportSemitones = semitones ?? transpose;

  async function downloadMidi() {
    setExporting("midi");
    setExportError(null);
    try {
      const result = await apiFetch<ExportResponse>(
        `/v1/score-versions/${versionId}/exports`,
        {
          method: "POST",
          body: JSON.stringify({ format: "midi", quantized, semitones: exportSemitones }),
        },
        true,
      );
      if (!result.download_url) throw new Error("The MIDI export has no download URL");
      saveFile(result.download_url, exportFilename(instrument, exportSemitones, "transcription.mid"));
    } catch (caught) {
      setExportError(caught instanceof Error ? caught.message : "Could not download the MIDI file");
    } finally {
      setExporting(null);
    }
  }

  async function downloadPdf() {
    setExporting("pdf");
    setExportError(null);
    try {
      await downloadScorePdf(versionId, instrument, exportSemitones);
    } catch (caught) {
      setExportError(caught instanceof Error ? caught.message : "Could not generate the PDF");
    } finally {
      setExporting(null);
    }
  }

  const exportControls = (
    <div className="piano-export-controls" aria-label="Track downloads">
      <button
        type="button"
        className="secondary"
        aria-label={exporting === "midi" ? "Generating MIDI" : "Download MIDI"}
        title="Download MIDI"
        onClick={() => void downloadMidi()}
        disabled={exporting !== null}
      >
        <svg viewBox="0 0 24 24" aria-hidden="true">
          <path d="M5 5v11M5 7l8-2v9" />
          <circle cx="3.5" cy="17.5" r="2.5" />
          <circle cx="11.5" cy="15.5" r="2.5" />
          <path d="M18 7v11m-3-3 3 3 3-3" />
        </svg>
        <span>{exporting === "midi" ? "Generating MIDI…" : "Download MIDI"}</span>
      </button>
      <button
        type="button"
        className="secondary"
        aria-label={exporting === "pdf" ? "Generating PDF" : "Download score as PDF"}
        title="Download score as PDF"
        onClick={() => void downloadPdf()}
        disabled={exporting !== null}
      >
        <svg viewBox="0 0 24 24" aria-hidden="true">
          <path d="M5 3h9l5 5v12H5V3Z" />
          <path d="M14 3v5h5" />
          <path d="M12 11v6m-3-3 3 3 3-3" />
        </svg>
        <span>{exporting === "pdf" ? "Generating PDF…" : "Download score as PDF"}</span>
      </button>
    </div>
  );

  const handAssignments = useMemo(() => assignPianoHands(notes), [notes]);

  const activeHandsByPitch = useMemo(() => {
    const handsByPitch = new Map<number, Set<PianoHand>>();
    for (const note of notes) {
      if (
        note.startSeconds > position + 0.015 ||
        note.startSeconds + note.durationSeconds <= position
      ) {
        continue;
      }
      const pitch = transposePitch(note.pitch, transpose);
      const hand = handAssignments.get(note.id) ?? (note.pitch < 60 ? "left" : "right");
      const hands = handsByPitch.get(pitch) ?? new Set<PianoHand>();
      hands.add(hand);
      handsByPitch.set(pitch, hands);
    }
    return handsByPitch;
  }, [handAssignments, notes, position, transpose]);

  const visibleNotes = useMemo(
    () =>
      notes.filter(
        (note) =>
          note.startSeconds + note.durationSeconds >= position &&
          note.startSeconds <= position + LOOKAHEAD_SECONDS,
      ),
    [notes, position],
  );

  const activeNames = (hand: PianoHand) =>
    [...activeHandsByPitch.entries()]
      .filter(([, hands]) => hands.has(hand))
      .map(([pitch]) => pitch)
      .sort((left, right) => left - right)
      .map(noteName)
      .join(" · ");
  const activeKeyClass = (pitch: number) => {
    const hands = activeHandsByPitch.get(pitch);
    if (!hands) return "";
    if (hands.size > 1) return "active active-both";
    return `active active-${hands.has("left") ? "left" : "right"}`;
  };
  const activeKeyLabel = (pitch: number) => {
    const hands = activeHandsByPitch.get(pitch);
    if (!hands) return "";
    if (hands.size > 1) return ", active, both hands";
    return `, active, ${hands.has("left") ? "left" : "right"} hand`;
  };
  const soundLabel =
    instrument === "drums"
      ? "Sampled drums"
      : (SOUNDFONT_INSTRUMENTS[instrument]?.label ?? "Acoustic piano");
  const loadingLabel =
    sampleProgress && sampleProgress.total > 0
      ? `Loading ${soundLabel.toLowerCase()} ${sampleProgress.loaded}/${sampleProgress.total}…`
      : `Preparing ${soundLabel.toLowerCase()}…`;

  if (exportsOnly) {
    return (
      <div className="midi-focused-exports">
        {exportControls}
        {exportError && <p className="error">{exportError}</p>}
      </div>
    );
  }

  if (!expanded) {
    return (
      <div className="piano-player-launch">
        <button type="button" className="secondary" onClick={openAndPlay}>
          ▶ Play (MIDI) and show keyboard
        </button>
        {exportControls}
        {exportError && <p className="error">{exportError}</p>}
      </div>
    );
  }

  return (
    <div className="piano-player">
      <div className="piano-player-controls">
        <button type="button" className="secondary" onClick={playing ? pause : play} disabled={loading}>
          {loading ? loadingLabel : playing ? "❚❚ Pause" : "▶ Play"}
        </button>
        <button type="button" className="secondary" onClick={restart} disabled={!loaded}>
          Restart
        </button>
        <span role="timer" aria-live="off">
          {formatTime(position)} / {formatTime(duration)}
        </span>
      </div>
      {exportControls}
      {exportError && <p className="error">{exportError}</p>}

      <div className="piano-seek-controls">
        <label className="piano-seek-heading" htmlFor={`piano-position-${versionId}`}>
          <span>Song position</span>
          <strong>{formatTime(position)}</strong>
        </label>
        <input
          id={`piano-position-${versionId}`}
          type="range"
          min={0}
          max={Math.max(duration, 0.01)}
          step={0.05}
          value={Math.min(position, duration)}
          aria-label="Song position"
          aria-valuetext={`${formatTime(position)} of ${formatTime(duration)}`}
          onPointerDown={(event) => {
            event.currentTarget.setPointerCapture(event.pointerId);
            beginSeek();
          }}
          onPointerUp={commitSeek}
          onPointerCancel={commitSeek}
          onKeyDown={(event) => {
            if (
              ["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End", "PageUp", "PageDown"].includes(
                event.key,
              )
            ) {
              beginSeek();
            }
          }}
          onKeyUp={commitSeek}
          onBlur={commitSeek}
          onChange={(event) => updateSeek(Number(event.target.value))}
          disabled={!loaded || loading}
        />
        <div className="piano-seek-scale" aria-hidden="true">
          <span>0:00</span>
          <span>{formatTime(duration)}</span>
        </div>
      </div>

      <div className="piano-player-settings" aria-label="Playback settings">
        <label>
          <span>Speed</span>
          <select
            value={speedDivisor}
            onChange={(event) => changePlayback(Number(event.target.value), transpose)}
            disabled={loading}
          >
            <option value={1}>Normal</option>
            <option value={2}>÷ 2</option>
            <option value={3}>÷ 3</option>
            <option value={4}>÷ 4</option>
            <option value={5}>÷ 5</option>
          </select>
        </label>
        <div className="piano-transpose-control">
          <span>Pitch</span>
          <button
            type="button"
            className="secondary piano-step-button"
            aria-label="Lower by one semitone"
            onClick={() => changePlayback(speedDivisor, transpose - 1)}
            disabled={loading || transpose <= -6}
          >
            −
          </button>
          <input
            type="range"
            min={-6}
            max={6}
            step={1}
            value={transpose}
            aria-label="Transposition in semitones"
            onChange={(event) => changePlayback(speedDivisor, Number(event.target.value))}
            disabled={loading}
          />
          <button
            type="button"
            className="secondary piano-step-button"
            aria-label="Raise by one semitone"
            onClick={() => changePlayback(speedDivisor, transpose + 1)}
            disabled={loading || transpose >= 6}
          >
            +
          </button>
          <output aria-live="polite">
            {transpose > 0 ? `+${transpose}` : transpose} st
          </output>
        </div>
        <span className="piano-effective-duration">
          Duration at this speed: {formatTime(duration * speedDivisor)}
        </span>
      </div>

      {error && <p className="error">{error}</p>}
      <div className="piano-hand-legend" aria-label="Hand legend">
        <span className="hand-left"><i aria-hidden="true" /> Left hand</span>
        <span className="hand-right"><i aria-hidden="true" /> Right hand</span>
        <small>Suggested automatic assignment</small>
      </div>
      <div className="piano-now-playing" aria-live="polite">
        <div className="hand-left">
          <span>Left</span>
          <strong>{activeNames("left") || "—"}</strong>
        </div>
        <div className="hand-right">
          <span>Right</span>
          <strong>{activeNames("right") || "—"}</strong>
        </div>
      </div>

      <div className="piano-visual-scroll" ref={visualScrollRef}>
        <div className="piano-visual-inner">
          <div className="piano-roll" aria-label="Upcoming and active notes">
            <div className="piano-roll-grid" aria-hidden="true" />
            {visibleNotes.map((note) => {
              const pitch = transposePitch(note.pitch, transpose);
              const hand = handAssignments.get(note.id) ?? (note.pitch < 60 ? "left" : "right");
              const geometry = geometryForPitch(pitch);
              if (!geometry) return null;
              const visibleStart = Math.max(position, note.startSeconds);
              const visibleEnd = Math.min(
                position + LOOKAHEAD_SECONDS,
                note.startSeconds + note.durationSeconds,
              );
              const bottom = ((visibleStart - position) / LOOKAHEAD_SECONDS) * 100;
              const height = Math.max(
                1.6,
                ((visibleEnd - visibleStart) / LOOKAHEAD_SECONDS) * 100,
              );
              return (
                <div
                  key={note.id}
                  className={`piano-roll-note hand-${hand}`}
                  style={{
                    left: `${geometry.left + geometry.width * 0.12}%`,
                    width: `${geometry.width * 0.76}%`,
                    bottom: `${bottom}%`,
                    height: `${height}%`,
                    opacity: 0.58 + (note.velocity / 127) * 0.42,
                  }}
                  title={`${noteName(pitch)} · ${hand === "left" ? "left" : "right"} hand · ${note.startSeconds.toFixed(2)} s`}
                />
              );
            })}
            <div className="piano-roll-now" aria-hidden="true" />
          </div>
          <div className="piano-keyboard" aria-label="88-key piano keyboard">
            {WHITE_PITCHES.map((pitch) => {
              const geometry = geometryForPitch(pitch)!;
              return (
                <div
                  key={pitch}
                  className={`piano-key white ${activeKeyClass(pitch)}`}
                  style={{ left: `${geometry.left}%`, width: `${geometry.width}%` }}
                  aria-label={`${noteName(pitch)}${activeKeyLabel(pitch)}`}
                >
                  {pitch % 12 === 0 && <span>{noteName(pitch)}</span>}
                </div>
              );
            })}
            {PIANO_PITCHES.filter((pitch) => !WHITE_CLASSES.has(pitch % 12)).map((pitch) => {
              const geometry = geometryForPitch(pitch)!;
              return (
                <div
                  key={pitch}
                  className={`piano-key black ${activeKeyClass(pitch)}`}
                  style={{ left: `${geometry.left}%`, width: `${geometry.width}%` }}
                  aria-label={`${noteName(pitch)}${activeKeyLabel(pitch)}`}
                />
              );
            })}
          </div>
        </div>
      </div>
      <small className="midi-score-credit">
        {soundLabel} · FluidR3_GM · suggested hand assignment · notes descend during the next {LOOKAHEAD_SECONDS} s
      </small>
    </div>
  );
}
