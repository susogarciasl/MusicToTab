"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { apiFetch } from "../lib/api";
import { engraveScore, splitIntoLines, type ScoreLine } from "../lib/engraving";
import { useModalFocusTrap } from "../lib/modal-focus";
import type { Waveform } from "../lib/waveforms";
import { ScoreSynth } from "../lib/score-synth";
import { SongAudio, takeStage, wakeAudio, type AskRendition } from "../lib/song-audio";
import { NOTES_TEMPO_MIN, RECORDING_TEMPO_MIN, TEMPO_SETTLE_MS } from "../lib/tempo";
import {
  barAt,
  barEnd,
  barStart,
  countIn,
  lateEntry,
  playheadX,
  toggleTrack,
  trackName,
  type CountIn,
  type PlayAlongTrack,
  type Timeline,
} from "../lib/play-along";
import TempoControl from "./TempoControl";

export interface PlayAlongScore {
  versionId: string;
  label: string;
  semitones?: number;
}

interface Props {
  score: PlayAlongScore;
  /** Con qué suena la partitura si se pide oírla. */
  instrument?: string;
  tracks: PlayAlongTrack[];
  duration?: number;
  /** Lo que suena, con su volumen: empieza con lo elegido en el mezclador. */
  mix: Map<string, number>;
  onMixChange: (mix: Map<string, number>) => void;
  /** Lo que suena cada pista: avisa si lo elegido tarda en entrar. */
  waveforms?: Map<string, Waveform>;
  onSeparate?: () => void;
  /** Enlace nuevo de una pista, si el que había ha caducado. */
  freshUrl?: (trackId: string) => Promise<string | null>;
  askRendition?: AskRendition;
  /** Velocidad con la que se abre, en %. */
  initialTempo?: number;
  onTempoChange?: (tempo: number) => void;
  onClose: () => void;
}

export default function PlayAlong({
  score,
  instrument = "piano",
  tracks,
  duration,
  mix,
  onMixChange,
  waveforms,
  onSeparate,
  freshUrl,
  askRendition,
  initialTempo = 100,
  onTempoChange,
  onClose,
}: Props) {
  const [lines, setLines] = useState<ScoreLine[]>([]);
  const [timeline, setTimeline] = useState<Timeline | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [state, setState] = useState<"stopped" | "loading" | "playing">("stopped");
  const [bar, setBar] = useState(0);
  /** Compás desde el que se escucha lo elegido: donde se empezó o donde se cambió la mezcla. */
  const [heardFrom, setHeardFrom] = useState(0);
  const [progress, setProgress] = useState("");
  const [count, setCount] = useState<{ label: number; total: number; accent: boolean } | null>(null);
  const [stage, setStage] = useState({ width: 0, height: 0 });
  const dialogRef = useModalFocusTrap<HTMLDivElement>(true, onClose);
  const stageRef = useRef<HTMLDivElement | null>(null);
  const sheetRef = useRef<HTMLDivElement | null>(null);
  const headRef = useRef<HTMLElement | null>(null);
  const leadHeadRef = useRef<HTMLElement | null>(null);
  const audioRef = useRef<SongAudio | null>(null);
  const frameRef = useRef(0);
  const leadRef = useRef<CountIn | null>(null);
  const barRef = useRef(0);
  const lineRef = useRef(-1);
  const attemptRef = useRef(0);
  const [tempo, setTempo] = useState(() =>
    Math.max(mix.size > 0 ? RECORDING_TEMPO_MIN : NOTES_TEMPO_MIN, initialTempo),
  );
  const tempoRef = useRef(tempo);
  const tempoTimerRef = useRef(0);
  const synthRef = useRef<ScoreSynth | null>(null);
  /** Suenan las notas de la partitura. */
  const [notesOn, setNotesOn] = useState(false);
  const notesOnRef = useRef(false);
  const mixBeforeNotesRef = useRef<Map<string, number> | null>(null);
  /** El servidor está haciendo la grabación a esta velocidad o en este tono. */
  const [preparing, setPreparing] = useState(false);

  // Todas las pistas de la sesión: cambiar la mezcla no puede volver a cargar la partitura.
  const signature = tracks.map((track) => track.id).join("|");
  const tracksRef = useRef(tracks);
  tracksRef.current = tracks;
  const freshUrlRef = useRef(freshUrl);
  freshUrlRef.current = freshUrl;

  useEffect(() => {
    let cancelled = false;
    setError(null);
    (async () => {
      const [timing, engraving] = await Promise.all([
        apiFetch<Timeline>(`/v1/score-versions/${score.versionId}/timeline`, {}, true),
        engraveScore(score.versionId, score.semitones ?? 0),
      ]);
      try {
        if (cancelled) return;
        setLines(splitIntoLines(engraving));
        setTimeline(timing);
      } finally {
        engraving.dispose();
      }
    })().catch((caught) => {
      if (!cancelled) setError(caught instanceof Error ? caught.message : "Could not open the score");
    });
    return () => {
      cancelled = true;
    };
  }, [score.semitones, score.versionId]);

  useEffect(() => {
    if (!timeline) return;
    const audio = new SongAudio(tracksRef.current, {
      duration,
      semitones: timeline.semitones + (score.semitones ?? 0),
      freshUrl: async (id) => (await freshUrlRef.current?.(id)) ?? null,
      tempo: tempoRef.current,
      askRendition,
      onPreparing: setPreparing,
      onInterrupted: () => haltRef.current(),
      onError: (caught) => setError(caught.message),
    });
    audioRef.current = audio;
    return () => {
      // También si cambian las pistas a mitad (p. ej. al acabar de separarlas).
      attemptRef.current += 1;
      window.clearTimeout(tempoTimerRef.current);
      window.cancelAnimationFrame(frameRef.current);
      leadRef.current = null;
      setCount(null);
      setState("stopped");
      setPreparing(false);
      synthRef.current?.stop();
      audio.close();
      audioRef.current = null;
    };
  }, [askRendition, duration, score.semitones, signature, timeline]);

  useEffect(() => {
    const synth = new ScoreSynth(score.versionId, instrument, score.semitones ?? 0);
    synthRef.current = synth;
    return () => {
      synth.close();
      synthRef.current = null;
    };
  }, [instrument, score.semitones, score.versionId]);

  useEffect(() => {
    audioRef.current?.setMix(mix);
    audioRef.current?.prepare();
  }, [mix, timeline]);

  useEffect(() => {
    const element = stageRef.current;
    if (!element) return;
    const observer = new ResizeObserver(([entry]) => {
      const { width, height } = entry.contentRect;
      setStage({ width, height });
    });
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  // Tocando nadie roza la pantalla: que no se apague.
  useEffect(() => {
    if (state !== "playing" || !("wakeLock" in navigator)) return;
    let lock: WakeLockSentinel | null = null;
    let released = false;
    navigator.wakeLock
      .request("screen")
      .then((granted) => {
        if (released) void granted.release();
        else lock = granted;
      })
      .catch(() => undefined);
    return () => {
      released = true;
      void lock?.release();
    };
  }, [state]);

  /** Escala para que quepan a la vez la línea que se toca y la siguiente. */
  const layout = useMemo(() => {
    if (lines.length === 0 || stage.width === 0) return null;
    const tallest = Math.max(
      ...lines.map((line, index) => line.height + (lines[index + 1]?.height ?? 0)),
    );
    const scale = Math.min(stage.width / lines[0].width, stage.height / tallest);
    let top = 0;
    const tops = lines.map((line) => {
      const own = top;
      top += line.height * scale;
      return own;
    });
    const places = new Map<number, { line: number; bar: number }>();
    lines.forEach((line, lineIndex) =>
      line.bars.forEach((item, barIndex) =>
        places.set(item.index, { line: lineIndex, bar: barIndex }),
      ),
    );
    return { scale, tops, places, width: lines[0].width * scale };
  }, [lines, stage]);

  /** Pone la barra en un compás impreso y su línea arriba. */
  const showAt = useCallback(
    (printedBar: number, seconds: number, moveHead = true) => {
      const head = headRef.current;
      const sheet = sheetRef.current;
      const place = layout?.places.get(printedBar);
      if (!timeline || !layout || !place || !head || !sheet) return;
      const line = lines[place.line];
      sheet.style.transform = `translate3d(0, ${-layout.tops[place.line]}px, 0)`;
      if (lineRef.current !== place.line) {
        lineRef.current = place.line;
        // Solo la línea que se toca y la siguiente; la anterior se ve mientras sale.
        [...sheet.querySelectorAll<HTMLElement>(".play-along-line")].forEach((element, index) => {
          element.style.visibility =
            index >= place.line - 1 && index <= place.line + 1 ? "visible" : "hidden";
        });
      }
      head.style.opacity = moveHead ? "1" : "0";
      const x = playheadX(timeline.bars[printedBar], line.bars[place.bar], seconds) * layout.scale;
      const y = layout.tops[place.line] + (line.staffTop - 12) * layout.scale;
      head.style.height = `${(line.staffBottom - line.staffTop + 24) * layout.scale}px`;
      head.style.transform = `translate3d(${x}px, ${y}px, 0)`;
    },
    [layout, lines, timeline],
  );

  const goTo = useCallback((next: number) => {
    barRef.current = next;
    setBar(next);
  }, []);

  useEffect(() => {
    if (timeline && state !== "playing") showAt(bar, barStart(timeline.bars[bar]));
  }, [bar, showAt, state, timeline]);

  useEffect(() => {
    if (state !== "playing") setHeardFrom(bar);
  }, [bar, state]);
  useEffect(() => setHeardFrom(barRef.current), [mix]);

  const entry = useMemo(
    () => (notesOn ? null : lateEntry(timeline, waveforms, tracks, mix, heardFrom)),
    [heardFrom, mix, notesOn, timeline, tracks, waveforms],
  );

  const halt = useCallback(() => {
    attemptRef.current += 1;
    window.cancelAnimationFrame(frameRef.current);
    audioRef.current?.stop();
    synthRef.current?.stop();
    leadRef.current = null;
    setCount(null);
    setState("stopped");
  }, []);

  const haltRef = useRef(halt);
  haltRef.current = halt;

  // El bucle usa siempre la escala actual, aunque se gire la tableta a mitad.
  const drawRef = useRef<() => void>(() => undefined);
  drawRef.current = () => {
    const audio = audioRef.current;
    const lead = leadRef.current;
    if (!audio || !timeline || !lead) return;
    const seconds = audio.position;
    if (seconds >= barEnd(timeline.bars[timeline.bars.length - 1])) {
      halt();
      goTo(0);
      return;
    }
    if (seconds < lead.end) {
      const passed = lead.clicks.filter((click) => click.time <= seconds + 0.01);
      const click = passed[passed.length - 1];
      setCount((current) =>
        current?.label === click?.label
          ? current
          : click
            ? { label: click.label, total: lead.clicks.length, accent: click.accent }
            : { label: 0, total: lead.clicks.length, accent: false },
      );
      if (lead.printedBar !== null) {
        showAt(lead.printedBar, Math.max(lead.start, seconds));
      } else {
        showAt(barRef.current, lead.end, false);
        const progress = Math.max(0, (seconds - lead.start) / (lead.end - lead.start));
        if (leadHeadRef.current) leadHeadRef.current.style.left = `${progress * 100}%`;
      }
    } else {
      setCount(null);
      const current = Math.max(barRef.current, barAt(timeline, seconds));
      if (current !== barRef.current) goTo(current);
      showAt(current, seconds);
    }
    frameRef.current = window.requestAnimationFrame(() => drawRef.current());
  };

  async function playFrom(start: number) {
    const audio = audioRef.current;
    if (!audio || !timeline) return;
    halt();
    const attempt = attemptRef.current;
    takeStage(halt);
    setError(null);
    setProgress("");
    setState("loading");
    goTo(start);
    const lead = countIn(timeline, start);
    try {
      audio.setMix(mix);
      void audio.setRendition({ tempo: tempoRef.current });
      if (notesOnRef.current) {
        // La salida se abre dentro del toque; bajar los sonidos puede tardar.
        await synthRef.current?.load(await wakeAudio());
        if (attempt !== attemptRef.current) return;
      }
      const started = await audio.play({
        from: lead.end,
        lead,
        onProgress: (ready, total) => {
          if (attempt !== attemptRef.current) return;
          setProgress(total > 1 ? ` ${Math.min(ready + 1, total)}/${total}` : "");
        },
      });
      if (attempt !== attemptRef.current || !started) return;
      leadRef.current = lead;
      startNotes(lead.end);
      setState("playing");
      frameRef.current = window.requestAnimationFrame(() => drawRef.current());
    } catch (caught) {
      if (attempt !== attemptRef.current) return;
      halt();
      setError(caught instanceof Error ? caught.message : "Could not play the tracks");
    }
  }

  /** Pone las notas con lo que ya está sonando. */
  function startNotes(from: number) {
    const audio = audioRef.current;
    if (!notesOnRef.current || !audio?.playing) return;
    synthRef.current?.play(from, audio.rendition.tempo / 100, () => audio.clock);
  }

  /** Oír la partitura es oírla sola: después se le puede añadir lo que se quiera de la grabación. */
  async function toggleNotes() {
    const on = !notesOnRef.current;
    notesOnRef.current = on;
    setNotesOn(on);
    if (!on) {
      synthRef.current?.stop();
      if (mix.size === 0 && mixBeforeNotesRef.current) changeMix(mixBeforeNotesRef.current);
      return;
    }
    mixBeforeNotesRef.current = mix;
    changeMix(new Map());
    if (state !== "playing") {
      if (state === "loading") void playFrom(barRef.current);
      return;
    }
    const attempt = attemptRef.current;
    try {
      await synthRef.current?.load(await wakeAudio());
      const audio = audioRef.current;
      if (attempt !== attemptRef.current || !audio) return;
      startNotes(Math.max(leadRef.current?.end ?? 0, audio.clock));
    } catch (caught) {
      if (attempt !== attemptRef.current) return;
      halt();
      setError(caught instanceof Error ? caught.message : "Could not play the score");
    }
  }

  function changeMix(next: Map<string, number>) {
    // Una grabación no se puede poner tan despacio como las notas.
    if (next.size > 0 && tempoRef.current < RECORDING_TEMPO_MIN) changeTempo(RECORDING_TEMPO_MIN);
    onMixChange(next);
  }

  function changeTempo(next: number) {
    tempoRef.current = next;
    setTempo(next);
    onTempoChange?.(next);
    window.clearTimeout(tempoTimerRef.current);
    tempoTimerRef.current = window.setTimeout(() => void applyTempoRef.current(), TEMPO_SETTLE_MS);
  }

  /** Sigue sonando como estaba hasta tener la grabación a la velocidad nueva. */
  async function applyTempo() {
    const audio = audioRef.current;
    const wanted = tempoRef.current;
    if (!audio) return;
    if (state === "loading") {
      if (audio.rendition.tempo !== wanted) void playFrom(barRef.current);
      return;
    }
    try {
      if (state === "stopped") {
        await audio.setRendition({ tempo: wanted });
        audio.prepare();
        return;
      }
      if (!(await audio.ready({ tempo: wanted }))) return;
      const lead = leadRef.current;
      if (!lead || !audio.playing) return;
      // A mitad del compás de entrada se vuelve a contar entero.
      if (audio.position < lead.end) void playFrom(barRef.current);
      else {
        synthRef.current?.stop();
        await audio.setRendition({ tempo: wanted });
        if (audioRef.current === audio) startNotes(audio.clock);
      }
    } catch (caught) {
      if (audioRef.current !== audio || tempoRef.current !== wanted) return;
      halt();
      setError(caught instanceof Error ? caught.message : "Could not change the tempo");
    }
  }
  const applyTempoRef = useRef(applyTempo);
  applyTempoRef.current = applyTempo;

  function pick(next: number) {
    if (!timeline) return;
    const target = Math.max(0, Math.min(timeline.bars.length - 1, next));
    if (state === "stopped") goTo(target);
    else void playFrom(target);
  }

  function tapScore(event: React.MouseEvent<HTMLDivElement>) {
    if (!layout) return;
    const box = event.currentTarget.getBoundingClientRect();
    const x = (event.clientX - box.left) / layout.scale;
    const y = event.clientY - box.top;
    const lineIndex = layout.tops.findLastIndex((top) => top <= y);
    const line = lines[lineIndex];
    const target = line?.bars.find((item) => x < item.right) ?? line?.bars[line.bars.length - 1];
    if (target) pick(target.index);
  }

  const total = timeline?.bars.length ?? 0;
  const ready = timeline !== null && layout !== null;
  const beats = timeline?.numerator ?? 4;
  const stripActive = state === "playing" && count !== null && leadRef.current?.printedBar === null;

  return (
    <div ref={dialogRef} className="play-along" role="dialog" aria-modal="true" aria-label={`Play along with ${score.label}`}>
      <header className="play-along-top">
        <button type="button" className="play-along-close" onClick={onClose} aria-label="Close the score">×</button>
        <strong title={score.label}>{score.label}</strong>
        <div className="play-along-tracks" role="group" aria-label="What you hear">
          <button
            type="button"
            aria-pressed={notesOn}
            className={notesOn ? "is-on" : ""}
            onClick={() => void toggleNotes()}
          >
            ♪ Score
          </button>
          {tracks.map((track) => (
            <button
              key={track.id}
              type="button"
              aria-pressed={mix.has(track.id)}
              className={mix.has(track.id) ? "is-on" : ""}
              onClick={() => changeMix(toggleTrack(mix, tracks, track))}
            >
              <i style={{ background: track.color }} />
              {trackName(track)}
            </button>
          ))}
          {onSeparate && (
            <button type="button" className="play-along-separate" onClick={onSeparate}>
              + Separate the voice and the instruments
            </button>
          )}
        </div>
      </header>

      <div className={`play-along-count ${stripActive ? "is-active" : ""}`} aria-hidden="true">
        {/* El compás de entrada va aquí, fuera de la partitura, para no mover sus compases. */}
        <div className="play-along-count-staff">
          {Array.from({ length: beats }, (_, index) => (
            <span
              key={index}
              className={count?.label === index + 1 ? "is-now" : ""}
              style={{ left: `${(((index - (stripActive && bar === 0 ? (timeline?.pickup ?? 0) * ((timeline?.denominator ?? 4) / 4) : 0) + beats) % beats) / beats) * 100}%` }}
            >
              {index + 1}
            </span>
          ))}
          <b ref={leadHeadRef} />
        </div>
      </div>
      {preparing && (
        <p className="play-along-entry is-preparing" role="status">
          Preparing the recording {tempo === 100 ? "in this key" : "at this tempo"}. It only takes a while the first time.
        </p>
      )}
      {entry && !preparing && state !== "loading" && bar < entry.bar && !stripActive && (
        <p className="play-along-entry" role="status">
          <span>{entry.text}</span>
          <button type="button" onClick={() => pick(entry.bar)}>Go to bar {entry.bar + 1}</button>
        </p>
      )}

      <div ref={stageRef} className="play-along-stage">
        {error ? (
          <p className="play-along-message" role="alert">{error}</p>
        ) : !ready ? (
          <p className="play-along-message">Preparing the score…</p>
        ) : null}
        <div
          ref={sheetRef}
          className="play-along-sheet"
          style={{ width: layout?.width }}
          onClick={tapScore}
        >
          {layout &&
            lines.map((line, index) => (
              <div
                key={index}
                className="play-along-line"
                style={{ height: line.height * layout.scale, visibility: "hidden" }}
                ref={(element) => {
                  if (element && element.firstChild !== line.svg) element.replaceChildren(line.svg);
                }}
              />
            ))}
          <i ref={headRef} className="play-along-head" />
        </div>
      </div>

      <footer className="play-along-transport">
        <button
          type="button"
          className="play-along-main"
          disabled={!ready}
          onClick={() => (state === "stopped" ? void playFrom(bar) : halt())}
        >
          {state === "stopped" ? "▶ Play" : state === "loading" ? `Loading${progress}…` : "❚❚ Pause"}
        </button>
        <TempoControl tempo={tempo} min={mix.size > 0 ? RECORDING_TEMPO_MIN : NOTES_TEMPO_MIN} timeline={timeline} onChange={changeTempo} />
        <button type="button" disabled={!ready} onClick={() => pick(0)}>⏮ Start</button>
        <button type="button" disabled={!ready || bar === 0} aria-label="Previous bar" onClick={() => pick(bar - 1)}>‹</button>
        <label>
          <span>Bar {bar + 1} of {total || "—"}</span>
          <input
            type="range"
            min={0}
            max={Math.max(0, total - 1)}
            value={bar}
            disabled={!ready}
            aria-label="Bar"
            onChange={(event) => pick(Number(event.target.value))}
          />
        </label>
        <button type="button" disabled={!ready || bar >= total - 1} aria-label="Next bar" onClick={() => pick(bar + 1)}>›</button>
        <small>One bar is counted before you start. Tap any bar to start there.</small>
      </footer>
    </div>
  );
}
