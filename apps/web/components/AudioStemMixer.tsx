"use client";

import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { apiFetch } from "../lib/api";
import { useModalFocusTrap } from "../lib/modal-focus";
import { SongAudio, takeStage, type AskRendition } from "../lib/song-audio";
import { waveformBars, type Waveform } from "../lib/waveforms";

export interface AudioMixerTrack {
  id: string;
  label: string;
  url: string;
  color: string;
  kind: "mix" | "stem";
  stemName?: string;
  defaultSelected?: boolean;
  mp3ExportUrl?: string;
  canSplitGuitars?: boolean;
}

export type TrackTranscriptionBackend = "muscriptor" | "high_resolution_piano";

interface Mp3ExportResponse {
  download_url: string | null;
}

interface Props {
  tracks: AudioMixerTrack[];
  /** Lo que suena cada pista, para dibujarla. */
  waveforms?: Map<string, Waveform>;
  /** Lo que dura la canción. */
  duration?: number | null;
  /** Enlace nuevo de una pista, si el que había ha caducado. */
  freshUrl?: (trackId: string) => Promise<string | null>;
  /** Enlace de una pista en otro tono. */
  askRendition?: AskRendition;
  mixExportUrl?: string;
  /** Otra cosa está sonando: calla sin perder la posición. */
  silenced?: boolean;
  /** Lo que se oye ahora, con su volumen. */
  onMixChange?: (mix: Map<string, number>) => void;
  onSelectTranscription?: (
    track: AudioMixerTrack,
    backend: TrackTranscriptionBackend,
  ) => void;
  onSplitGuitars?: (track: AudioMixerTrack) => void;
}

const SPECTRUM_BANDS = 64;
const SPECTRUM_MIN_HZ = 40;
const SPECTRUM_MAX_HZ = 16_000;
const WAVEFORM_BARS = 104;
const DEFAULT_VOLUME = 0.86;
/** Al arrastrar la posición no se vuelve a empezar en cada paso. */
const SETTLE_MS = 140;
/** Cada tono nuevo lo prepara el servidor: se espera a que se elija uno. */
const PITCH_SETTLE_MS = 500;

function formatTime(seconds: number): string {
  if (!Number.isFinite(seconds)) return "0:00.0";
  const safe = Math.max(0, seconds);
  const minutes = Math.floor(safe / 60);
  return `${minutes}:${(safe % 60).toFixed(1).padStart(4, "0")}`;
}

function TrackWaveform({
  track,
  waveform,
  position,
  duration,
  onSeek,
}: {
  track: AudioMixerTrack;
  waveform?: Waveform;
  position: number;
  duration: number;
  onSeek: (value: number) => void;
}) {
  const bars = useMemo(() => waveformBars(waveform, WAVEFORM_BARS), [waveform]);
  return (
    <div className="mini-waveform">
      <span aria-hidden="true">
        {bars.map((height, index) => (
          <i key={index} style={{ height: `${Math.max(4, height * 94)}%`, background: track.color }} />
        ))}
        <b style={{ left: `${duration > 0 ? (position / duration) * 100 : 0}%` }} />
      </span>
      <input
        type="range"
        min={0}
        max={Math.max(0.01, duration)}
        step={0.02}
        value={Math.min(position, duration)}
        aria-label={`${track.label} position`}
        onChange={(event) => onSeek(Number(event.target.value))}
      />
    </div>
  );
}

export default function AudioStemMixer({
  tracks,
  waveforms,
  duration: songDuration,
  freshUrl,
  askRendition,
  mixExportUrl,
  silenced = false,
  onMixChange,
  onSelectTranscription,
  onSplitGuitars,
}: Props) {
  const audioRef = useRef<SongAudio | null>(null);
  const settleRef = useRef(0);
  const frequencyDataRef = useRef<Float32Array<ArrayBuffer> | null>(null);
  const spectrumCanvasRef = useRef<HTMLCanvasElement | null>(null);
  const animationRef = useRef<number | null>(null);
  const lastUiUpdateRef = useRef(0);
  /** Se ha pulsado Play y no se ha parado, aunque aún se estén cargando las pistas. */
  const wantedRef = useRef(false);
  const positionRef = useRef(0);
  const selectedRef = useRef(new Set(tracks.filter((track) => track.defaultSelected).map((track) => track.id)));
  const stemsBeforeMixRef = useRef<Set<string> | null>(null);
  const [selected, setSelected] = useState<Set<string>>(new Set(selectedRef.current));
  const [muted, setMuted] = useState<Set<string>>(new Set());
  const [solo, setSolo] = useState<Set<string>>(new Set());
  const [volumes, setVolumes] = useState<Record<string, number>>({});
  const [playing, setPlaying] = useState(false);
  const [position, setPosition] = useState(0);
  const [readDuration, setReadDuration] = useState(0);
  const duration = songDuration || readDuration;
  const [pitchSemitones, setPitchSemitones] = useState(0);
  const pitchRef = useRef(0);
  const pitchTimerRef = useRef(0);
  const [changingKey, setChangingKey] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [exporting, setExporting] = useState<string | null>(null);
  const [exportingMix, setExportingMix] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [spectrumExpanded, setSpectrumExpanded] = useState(false);
  const [openTrackMenu, setOpenTrackMenu] = useState<string | null>(null);
  const [pianoBackends, setPianoBackends] = useState<
    Record<string, TrackTranscriptionBackend>
  >({});
  const trackSheetRef = useModalFocusTrap<HTMLElement>(openTrackMenu !== null, () => setOpenTrackMenu(null));

  const signature = tracks.map((track) => track.id).join("|");
  const tracksRef = useRef(tracks);
  tracksRef.current = tracks;
  const freshUrlRef = useRef(freshUrl);
  freshUrlRef.current = freshUrl;

  function transcriptionBackendFor(track: AudioMixerTrack): TrackTranscriptionBackend {
    return track.stemName === "piano"
      ? pianoBackends[track.id] ?? "muscriptor"
      : "muscriptor";
  }

  function togglePianoBackend(track: AudioMixerTrack) {
    setPianoBackends((current) => ({
      ...current,
      [track.id]:
        (current[track.id] ?? "muscriptor") === "muscriptor"
          ? "high_resolution_piano"
          : "muscriptor",
    }));
  }

  useEffect(() => {
    const valid = new Set(tracks.map((track) => track.id));
    const next = new Set([...selectedRef.current].filter((id) => valid.has(id)));
    if (next.size === 0) {
      tracks.filter((track) => track.defaultSelected).forEach((track) => next.add(track.id));
    }
    selectedRef.current = next;
    setSelected(new Set(next));
  }, [signature, tracks]);

  const effectiveIds = useMemo(() => {
    const soloed = solo.size > 0;
    return [...selected].filter((id) => !muted.has(id) && (!soloed || solo.has(id)));
  }, [muted, selected, solo]);

  /** Lo que se oye, con su volumen. */
  const mix = useMemo(
    () => new Map(effectiveIds.map((id) => [id, volumes[id] ?? DEFAULT_VOLUME])),
    [effectiveIds, volumes],
  );

  const paintSpectrum = useCallback((active: boolean) => {
    const canvas = spectrumCanvasRef.current;
    if (!canvas) return;
    const width = canvas.clientWidth;
    const height = canvas.clientHeight;
    if (width <= 0 || height <= 0) return;

    const pixelRatio = Math.min(2, window.devicePixelRatio || 1);
    const targetWidth = Math.round(width * pixelRatio);
    const targetHeight = Math.round(height * pixelRatio);
    if (canvas.width !== targetWidth || canvas.height !== targetHeight) {
      canvas.width = targetWidth;
      canvas.height = targetHeight;
    }
    const drawing = canvas.getContext("2d");
    if (!drawing) return;
    drawing.setTransform(pixelRatio, 0, 0, pixelRatio, 0, 0);
    drawing.clearRect(0, 0, width, height);

    const analyser = audioRef.current?.analyser;
    if (!active || !analyser) return;
    let frequencyData = frequencyDataRef.current;
    if (!frequencyData || frequencyData.length !== analyser.frequencyBinCount) {
      frequencyData = new Float32Array(
        new ArrayBuffer(analyser.frequencyBinCount * Float32Array.BYTES_PER_ELEMENT),
      );
      frequencyDataRef.current = frequencyData;
    }
    analyser.getFloatFrequencyData(frequencyData);

    const sampleRate = analyser.context.sampleRate;
    const binWidth = sampleRate / analyser.fftSize;
    const frequencyRatio = SPECTRUM_MAX_HZ / SPECTRUM_MIN_HZ;
    const bandSlot = width / SPECTRUM_BANDS;
    const barGap = Math.min(4, Math.max(1.5, bandSlot * 0.18));
    const barWidth = Math.max(1, bandSlot - barGap);
    drawing.shadowBlur = 5;

    for (let band = 0; band < SPECTRUM_BANDS; band += 1) {
      const lowHz = SPECTRUM_MIN_HZ * frequencyRatio ** (band / SPECTRUM_BANDS);
      const highHz = SPECTRUM_MIN_HZ * frequencyRatio ** ((band + 1) / SPECTRUM_BANDS);
      const firstBin = Math.max(1, Math.floor(lowHz / binWidth));
      const lastBin = Math.min(frequencyData.length - 1, Math.max(firstBin, Math.ceil(highHz / binWidth)));
      let power = 0;
      let samples = 0;
      for (let bin = firstBin; bin <= lastBin; bin += 1) {
        const decibels = frequencyData[bin];
        if (Number.isFinite(decibels)) {
          power += 10 ** (decibels / 10);
          samples += 1;
        }
      }
      const bandDb = samples > 0 && power > 0 ? 10 * Math.log10(power / samples) : analyser.minDecibels;
      const level = Math.max(0, Math.min(1, (bandDb - analyser.minDecibels) / (analyser.maxDecibels - analyser.minDecibels)));
      if (level <= 0.002) continue;
      const barHeight = Math.max(1, level * height);
      // El tono recorre el espectro cromático de forma continua según la frecuencia. El nivel
      // modifica saturación y luminosidad: una misma banda conserva su familia de color, pero se
      // vuelve más viva y luminosa cuando aumenta su energía.
      const frequencyPosition = band / (SPECTRUM_BANDS - 1);
      const hue = 195 - frequencyPosition * 205;
      const saturation = 68 + level * 28;
      const lightness = 22 + level * 46;
      drawing.fillStyle = `hsl(${hue} ${saturation}% ${lightness}%)`;
      drawing.shadowColor = `hsl(${hue} ${Math.min(100, saturation + 4)}% ${Math.min(78, lightness + 8)}% / ${0.12 + level * 0.28})`;
      drawing.fillRect(band * bandSlot + barGap / 2, height - barHeight, barWidth, barHeight);
    }
  }, []);

  const stopAnimation = useCallback(() => {
    if (animationRef.current !== null) {
      window.cancelAnimationFrame(animationRef.current);
      animationRef.current = null;
    }
  }, []);

  const pause = useCallback(() => {
    wantedRef.current = false;
    window.clearTimeout(settleRef.current);
    audioRef.current?.stop();
    stopAnimation();
    paintSpectrum(false);
    setPlaying(false);
  }, [paintSpectrum, stopAnimation]);

  const animate = useCallback(() => {
    animationRef.current = window.requestAnimationFrame(animate);
    const audio = audioRef.current;
    // Cargando, o recolocándose: la posición es la que se ha pedido.
    if (!audio?.playing) return;
    const current = Math.max(positionRef.current, audio.position);
    positionRef.current = current;
    if (performance.now() - lastUiUpdateRef.current > 45) {
      setPosition(current);
      lastUiUpdateRef.current = performance.now();
    }
    paintSpectrum(true);
    const end = duration || audio.duration;
    if (end > 0 && current >= end - 0.03) pause();
  }, [duration, paintSpectrum, pause]);

  useEffect(() => {
    if (silenced) pause();
  }, [pause, silenced]);

  useEffect(() => {
    onMixChange?.(mix);
    // Sin nada que oír no hay nada en marcha.
    if (mix.size === 0) pause();
    audioRef.current?.setMix(mix);
  }, [mix, onMixChange, pause]);

  useEffect(() => {
    const audio = new SongAudio(tracksRef.current, {
      freshUrl: async (id) => (await freshUrlRef.current?.(id)) ?? null,
      askRendition,
      semitones: pitchRef.current,
      onInterrupted: pause,
      onError: (caught) => setError(caught.message),
    });
    audioRef.current = audio;
    return () => {
      window.clearTimeout(pitchTimerRef.current);
      pause();
      audio.close();
      audioRef.current = null;
    };
  }, [pause, askRendition, signature]);

  /** Empieza por donde esté la posición. */
  async function start() {
    const audio = audioRef.current;
    if (!audio) return;
    takeStage(pause);
    wantedRef.current = true;
    setPlaying(true);
    stopAnimation();
    animationRef.current = window.requestAnimationFrame(animate);
    setChangingKey(pitchRef.current !== 0);
    try {
      void audio.setRendition({ semitones: pitchRef.current });
      audio.setMix(mix);
      if (await audio.play({ from: positionRef.current })) setReadDuration(audio.duration);
    } catch (caught) {
      pause();
      setError(caught instanceof Error ? caught.message : "Could not start audio playback");
    } finally {
      setChangingKey(false);
    }
  }

  function play() {
    setError(null);
    if (effectiveIds.length === 0) {
      setError("Select at least one audible track.");
      return;
    }
    if (duration > 0 && positionRef.current >= duration - 0.05) positionRef.current = 0;
    void start();
  }

  function stop() {
    pause();
    positionRef.current = 0;
    setPosition(0);
  }

  const startRef = useRef(start);
  useEffect(() => {
    startRef.current = start;
  });

  function seek(next: number) {
    const target = Math.max(0, Math.min(duration, next));
    audioRef.current?.stop();
    positionRef.current = target;
    setPosition(target);
    window.clearTimeout(settleRef.current);
    if (!wantedRef.current) return;
    settleRef.current = window.setTimeout(() => void startRef.current(), SETTLE_MS);
  }

  function changePitch(next: number) {
    const semitones = Math.max(-6, Math.min(6, Math.round(next)));
    setPitchSemitones(semitones);
    pitchRef.current = semitones;
    window.clearTimeout(pitchTimerRef.current);
    pitchTimerRef.current = window.setTimeout(() => void applyPitch(semitones), PITCH_SETTLE_MS);
  }

  async function applyPitch(semitones: number) {
    setError(null);
    setChangingKey(wantedRef.current);
    try {
      await audioRef.current?.setRendition({ semitones });
    } catch {
      setError("Could not apply the requested pitch shift.");
    }
    // Si ya se ha pedido otro, el aviso es suyo.
    if (pitchRef.current === semitones) setChangingKey(false);
  }

  function toggleSelected(id: string) {
    const kindOf = new Map(tracks.map((track) => [track.id, track.kind]));
    const isMix = kindOf.get(id) === "mix";
    let next = new Set(selectedRef.current);
    if (next.has(id)) {
      next.delete(id);
      // Al quitar el original vuelven las pistas que había.
      if (isMix && stemsBeforeMixRef.current) next = new Set(stemsBeforeMixRef.current);
    } else if (isMix) {
      // El original ya contiene todas las pistas: a la vez sonarían dobles y desfasadas.
      stemsBeforeMixRef.current = next.size > 0 ? next : null;
      next = new Set([id]);
    } else {
      next = new Set([...next].filter((other) => kindOf.get(other) !== "mix"));
      next.add(id);
    }
    selectedRef.current = next;
    setSelected(new Set(next));
    setSolo((current) => new Set([...current].filter((soloed) => next.has(soloed))));
  }

  function toggleSolo(id: string) {
    const enabling = !solo.has(id);
    if (enabling && !selectedRef.current.has(id)) toggleSelected(id);
    setSolo((current) => {
      const next = new Set(current);
      if (enabling) next.add(id);
      else next.delete(id);
      return next;
    });
  }

  function toggleSet(id: string, current: Set<string>, setter: (value: Set<string>) => void) {
    const next = new Set(current);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    setter(next);
  }

  const pitchSuffix =
    pitchSemitones === 0 ? "" : ` (${pitchSemitones > 0 ? "+" : ""}${pitchSemitones})`;

  async function exportMp3(track: AudioMixerTrack) {
    if (!track.mp3ExportUrl) return;
    setError(null);
    setExporting(track.id);
    try {
      const transposed = pitchSemitones !== 0 && mixExportUrl;
      const exported = await apiFetch<Mp3ExportResponse>(
        transposed ? mixExportUrl : track.mp3ExportUrl,
        {
          method: "POST",
          ...(transposed && {
            body: JSON.stringify({
              tracks: [{ audio_asset_id: track.id, volume: 1 }],
              semitones: pitchSemitones,
            }),
          }),
        },
        true,
      );
      if (!exported.download_url) throw new Error("The MP3 download is not available");
      const link = document.createElement("a");
      link.href = exported.download_url;
      link.download = `${track.label}${pitchSuffix}.mp3`;
      document.body.appendChild(link);
      link.click();
      link.remove();
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Could not export the track to MP3");
    } finally {
      setExporting(null);
    }
  }

  async function exportSelectedMix() {
    if (!mixExportUrl) return;
    const audible = new Set(effectiveIds);
    const audibleTracks = tracks.filter((track) => audible.has(track.id));
    // El original suena solo: ya contiene todos los stems.
    const onlyOriginal = audibleTracks.length === 1 && audibleTracks[0].kind === "mix";
    const mixTracks = audibleTracks
      .filter((track) => onlyOriginal || track.kind === "stem")
      .map((track) => ({
        audio_asset_id: track.id,
        volume: volumes[track.id] ?? DEFAULT_VOLUME,
      }));
    if (mixTracks.length === 0) {
      setError("Select at least one audible track to export the mix.");
      return;
    }
    setError(null);
    setExportingMix(true);
    try {
      const exported = await apiFetch<Mp3ExportResponse>(
        mixExportUrl,
        {
          method: "POST",
          body: JSON.stringify({ tracks: mixTracks, semitones: pitchSemitones }),
        },
        true,
      );
      if (!exported.download_url) throw new Error("The mixed MP3 download is not available");
      const link = document.createElement("a");
      link.href = exported.download_url;
      link.download = `${onlyOriginal ? "original" : "selected-stems-mix"}${pitchSuffix}.mp3`;
      document.body.appendChild(link);
      link.click();
      link.remove();
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Could not export the selected mix");
    } finally {
      setExportingMix(false);
    }
  }

  if (tracks.length === 0) {
    return <div className="studio-empty">There is no playable mix or stems yet.</div>;
  }

  return (
    <div className="audio-mixer">
      <header className="audio-mixer-header">
        <div className="transport-bar">
          <div className="transport-primary">
            <button className="transport-main" type="button" onClick={playing ? pause : play} aria-label={playing ? "Pause" : "Play"}>
              {playing ? <span className="transport-pause-bars" aria-hidden="true">❚❚</span> : <span className="transport-play-triangle" aria-hidden="true" />}
            </button>
            <button className="transport-icon" type="button" onClick={stop} aria-label="Stop and return to the beginning">■</button>
            <output className="transport-time">{formatTime(position)}</output>
            <input
              className="transport-seek"
              type="range"
              min={0}
              max={Math.max(0.01, duration)}
              step={0.02}
              value={Math.min(position, duration)}
              aria-label="Audio position"
              onChange={(event) => seek(Number(event.target.value))}
            />
            <span className="transport-duration">{formatTime(duration)}</span>
            <button
              type="button"
              className="audio-settings-toggle"
              aria-expanded={settingsOpen}
              aria-controls="audio-transport-settings"
              onClick={() => setSettingsOpen((open) => !open)}
            >
              Settings
            </button>
          </div>
          <div id="audio-transport-settings" className={`audio-transport-settings ${settingsOpen ? "is-open" : ""}`}>
            <label className="transport-tone audio-pitch-control" title="Shift pitch without changing speed">
              <span>PITCH</span>
              <input
                type="range"
                min={-6}
                max={6}
                step={1}
                value={pitchSemitones}
                aria-label="Audio pitch shift in semitones"
                onChange={(event) => changePitch(Number(event.target.value))}
              />
              <output>{pitchSemitones > 0 ? `+${pitchSemitones}` : pitchSemitones}</output>
            </label>
            <button type="button" onClick={() => changePitch(0)} disabled={pitchSemitones === 0}>Reset pitch</button>
            {mixExportUrl && (
              <button
                type="button"
                className="mixer-mix-export"
                disabled={exportingMix}
                onClick={() => void exportSelectedMix()}
                title="Download what you are hearing, with its volume levels and pitch"
              >
                {exportingMix ? "Preparing mix…" : `Download mix MP3${pitchSuffix}`}
              </button>
            )}
            <span className={`transport-led ${playing ? "is-on" : ""}`} aria-hidden="true" />
            <span className="transport-label">AUDIO ENGINE</span>
          </div>
        </div>

        {changingKey && (
          <p className="audio-key-status is-preparing" role="status">
            Preparing the tracks in the new key. It only takes a while the first time.
          </p>
        )}
        <div className={`spectrum-panel ${spectrumExpanded ? "is-expanded" : ""}`} aria-label="Real-time spectrum analyzer from 40 Hz to 16 kHz">
          <canvas ref={spectrumCanvasRef} className="spectrum-canvas" aria-hidden="true" />
          <div className="spectrum-scale"><span>40 Hz</span><span>400 Hz</span><span>4 kHz</span><span>16 kHz</span></div>
          <button
            type="button"
            className="spectrum-expand"
            aria-pressed={spectrumExpanded}
            onClick={() => setSpectrumExpanded((expanded) => !expanded)}
          >
            {spectrumExpanded ? "Collapse analyzer" : "Expand analyzer"}
          </button>
        </div>
      </header>

      <div className="mixer-track-list">
        {tracks.map((track) => {
          const active = selected.has(track.id);
          const isMuted = muted.has(track.id);
          const isSolo = solo.has(track.id);
          const volume = volumes[track.id] ?? DEFAULT_VOLUME;
          return (
            <Fragment key={track.id}>
            <div className={`mixer-track mixer-track-desktop ${active ? "is-active" : ""}`}>
              <div className="mixer-track-state-controls" role="group" aria-label={`${track.label} playback state`}>
                <button
                  type="button"
                  className={`mixer-toggle mixer-select-toggle ${active ? "is-on" : ""}`}
                  aria-label={`Include ${track.label} in playback`}
                  aria-pressed={active}
                  title="Include track"
                  onClick={() => toggleSelected(track.id)}
                ><i style={{ background: track.color }} /></button>
                <button
                  type="button"
                  className={`mixer-toggle ${isMuted ? "is-on" : ""}`}
                  onClick={() => toggleSet(track.id, muted, setMuted)}
                  aria-pressed={isMuted}
                  aria-label={`Mute ${track.label}`}
                  title="Mute"
                >M</button>
                <button
                  type="button"
                  className={`mixer-toggle solo ${isSolo ? "is-on" : ""}`}
                  onClick={() => toggleSolo(track.id)}
                  aria-pressed={isSolo}
                  aria-label={`Solo ${track.label}`}
                  title="Solo"
                >S</button>
              </div>
              <strong>{track.label}</strong>
              <span className="mixer-track-kind">{track.kind === "mix" ? "MIX" : "STEM"}</span>
              <TrackWaveform track={track} waveform={waveforms?.get(track.id)} position={position} duration={duration} onSeek={seek} />
              <input
                className="mixer-volume"
                type="range"
                min={0}
                max={1}
                step={0.01}
                value={volume}
                aria-label={`${track.label} volume`}
                onChange={(event) => {
                  const next = Number(event.target.value);
                  setVolumes((current) => ({ ...current, [track.id]: next }));
                }}
              />
              <span className="mixer-db">{volume === 0 ? "−∞" : `${Math.round(20 * Math.log10(volume))}`} dB</span>
              <span className="mixer-guitar-split-slot">
                {track.canSplitGuitars && onSplitGuitars && (
                  <button
                    type="button"
                    className="mixer-guitar-split"
                    onClick={() => onSplitGuitars(track)}
                    title="Separate this guitar track into lead and rhythm guitars"
                  >
                    SPLIT GUITARS
                  </button>
                )}
              </span>
              <span className="mixer-piano-model-slot">
                {track.kind === "stem" && track.stemName === "piano" && (
                  <label
                    className={`mixer-model-switch ${transcriptionBackendFor(track) === "high_resolution_piano" ? "is-specialized" : ""}`}
                    title="Choose the model used to get the notes of this Piano track"
                  >
                    <input
                      type="checkbox"
                      role="switch"
                      aria-label="Use specialized piano model"
                      checked={transcriptionBackendFor(track) === "high_resolution_piano"}
                      onChange={() => togglePianoBackend(track)}
                    />
                    <span>
                      {transcriptionBackendFor(track) === "high_resolution_piano"
                        ? "PIANO AI"
                        : "MUSCRIPTOR"}
                    </span>
                    <i aria-hidden="true"><b /></i>
                  </label>
                )}
              </span>
              {onSelectTranscription && (
                <button
                  type="button"
                  className="mixer-transcribe"
                  onClick={() => onSelectTranscription(track, transcriptionBackendFor(track))}
                  title={`Get the notes and the score of ${track.label}`}
                >
                  GET NOTES
                </button>
              )}
              {track.mp3ExportUrl && (
                <button
                  type="button"
                  className="mixer-export"
                  disabled={exporting === track.id}
                  onClick={() => exportMp3(track)}
                  title={`Download ${track.label} as MP3`}
                >
                  {exporting === track.id ? "…" : "MP3 ↓"}
                </button>
              )}
            </div>
            <article className={`mixer-track-mobile ${active ? "is-active" : ""}`}>
              <header>
                <div className="mixer-track-state-controls" role="group" aria-label={`${track.label} playback state`}>
                  <button
                    type="button"
                    className={`mixer-toggle mixer-select-toggle ${active ? "is-on" : ""}`}
                    aria-label={`Include ${track.label} in playback`}
                    aria-pressed={active}
                    onClick={() => toggleSelected(track.id)}
                  ><i style={{ background: track.color }} /></button>
                  <button type="button" className={`mixer-toggle ${isMuted ? "is-on" : ""}`} aria-label={`Mute ${track.label}`} aria-pressed={isMuted} onClick={() => toggleSet(track.id, muted, setMuted)}>M</button>
                  <button type="button" className={`mixer-toggle solo ${isSolo ? "is-on" : ""}`} aria-label={`Solo ${track.label}`} aria-pressed={isSolo} onClick={() => toggleSolo(track.id)}>S</button>
                </div>
                <div><strong>{track.label}</strong><small>{track.kind === "mix" ? "Original mix" : "Separated track"}</small></div>
                <button
                  type="button"
                  className="mixer-mobile-menu-button"
                  aria-label={`${track.label} options`}
                  aria-expanded={openTrackMenu === track.id}
                  onClick={() => setOpenTrackMenu((current) => current === track.id ? null : track.id)}
                >•••</button>
              </header>
              <TrackWaveform track={track} waveform={waveforms?.get(track.id)} position={position} duration={duration} onSeek={seek} />
              <label className="mixer-mobile-volume">
                <span>Volume</span>
                <input
                  type="range"
                  min={0}
                  max={1}
                  step={0.01}
                  value={volume}
                  aria-label={`${track.label} volume`}
                  onChange={(event) => {
                    const next = Number(event.target.value);
                    setVolumes((current) => ({ ...current, [track.id]: next }));
                  }}
                />
                <output>{volume === 0 ? "−∞" : `${Math.round(20 * Math.log10(volume))}`} dB</output>
              </label>
              {openTrackMenu === track.id && (
                <>
                  <button type="button" className="mobile-track-scrim" aria-label="Close track options" onClick={() => setOpenTrackMenu(null)} />
                  <section ref={trackSheetRef} className="mobile-track-sheet" role="dialog" aria-modal="true" aria-label={`${track.label} options`}>
                    <header><strong>{track.label}</strong><button type="button" onClick={() => setOpenTrackMenu(null)} aria-label="Close options">×</button></header>
                    {track.canSplitGuitars && onSplitGuitars && <button type="button" onClick={() => { onSplitGuitars(track); setOpenTrackMenu(null); }}>Split into lead and rhythm guitars</button>}
                    {track.kind === "stem" && track.stemName === "piano" && (
                      <label className="mobile-piano-model-switch">
                        <span><strong>Piano model</strong><small>{transcriptionBackendFor(track) === "high_resolution_piano" ? "Specialized piano AI" : "MuScriptor"}</small></span>
                        <input
                          type="checkbox"
                          role="switch"
                          aria-label="Use specialized piano model"
                          checked={transcriptionBackendFor(track) === "high_resolution_piano"}
                          onChange={() => togglePianoBackend(track)}
                        />
                        <i aria-hidden="true"><b /></i>
                      </label>
                    )}
                    {onSelectTranscription && <button type="button" onClick={() => { onSelectTranscription(track, transcriptionBackendFor(track)); setOpenTrackMenu(null); }}>{track.kind === "stem" ? "Get the notes of this track" : "Get the notes of every instrument"}</button>}
                    {track.mp3ExportUrl && <button type="button" disabled={exporting === track.id} onClick={() => exportMp3(track)}>{exporting === track.id ? "Preparing MP3…" : "Download MP3"}</button>}
                  </section>
                </>
              )}
            </article>
            </Fragment>
          );
        })}
      </div>
      {error && <p className="studio-inline-error">{error}</p>}
    </div>
  );
}
