import type { Smplr } from "smplr";
import { apiFetch } from "./api";
import type { MusicalEvent } from "./score";

const SOUNDS: Record<string, string> = {
  piano: "acoustic_grand_piano",
  acoustic_piano: "acoustic_grand_piano",
  electric_piano: "electric_piano_1",
  guitar: "acoustic_guitar_steel",
  lead_guitar: "electric_guitar_clean",
  rhythm_guitar: "acoustic_guitar_steel",
  acoustic_guitar: "acoustic_guitar_steel",
  clean_electric_guitar: "electric_guitar_clean",
  distorted_electric_guitar: "distortion_guitar",
  bass: "acoustic_bass",
  acoustic_bass: "acoustic_bass",
  electric_bass: "electric_bass_finger",
  voice: "clarinet",
  vocals: "clarinet",
  string_ensemble: "string_ensemble_1",
  synth_strings: "synth_strings_1",
  brass_section: "brass_section",
  flutes: "flute",
  chromatic_percussion: "vibraphone",
  organ: "church_organ",
  violin: "violin",
  viola: "viola",
  cello: "cello",
  contrabass: "contrabass",
  orchestral_harp: "orchestral_harp",
  timpani: "timpani",
  orchestra_hit: "orchestra_hit",
  trumpet: "trumpet",
  trombone: "trombone",
  tuba: "tuba",
  french_horn: "french_horn",
  soprano_sax: "soprano_sax",
  alto_sax: "alto_sax",
  tenor_sax: "tenor_sax",
  baritone_sax: "baritone_sax",
  oboe: "oboe",
  english_horn: "english_horn",
  bassoon: "bassoon",
  clarinet: "clarinet",
  synth_lead: "lead_1_square",
  synth_pad: "pad_2_warm",
};

export const DRUMS: Record<string, { pitch: number; sample: string; label: string }> = {
  kick: { pitch: 36, sample: "kick", label: "Bass drum" },
  snare: { pitch: 38, sample: "snare", label: "Snare drum" },
  hihat_closed: { pitch: 42, sample: "hihat-close", label: "Closed hi-hat" },
  hihat_open: { pitch: 46, sample: "hihat-open", label: "Open hi-hat" },
  tom_low: { pitch: 45, sample: "tom-low", label: "Low tom" },
  tom_mid: { pitch: 47, sample: "mid-tom", label: "Mid tom" },
  tom_high: { pitch: 50, sample: "tom-hi", label: "High tom" },
  crash: { pitch: 49, sample: "cymbal", label: "Crash" },
  ride: { pitch: 51, sample: "cymbal", label: "Ride" },
};

export function transpose(pitch: number, semitones: number): number {
  return Math.max(0, Math.min(127, pitch + semitones));
}

export function openInstrument(
  smplr: typeof import("smplr"),
  context: AudioContext,
  instrument: string,
): Smplr {
  return instrument === "drums"
    ? smplr.DrumMachine(context, { instrument: "TR-808", volume: 88 })
    : smplr.Soundfont(context, {
        instrument: SOUNDS[instrument] ?? "acoustic_grand_piano",
        kit: "FluidR3_GM",
        volume: 88,
      });
}

const AHEAD_SECONDS = 2;
const VOLUME = 88;

/** Las notas de una partitura, tocadas con el reloj de la canción. */
export class ScoreSynth {
  private events: Promise<MusicalEvent[]> | null = null;
  private notes: MusicalEvent[] = [];
  private context: AudioContext | null = null;
  private instrument: Smplr | null = null;
  private stops: Array<(time?: number) => void> = [];
  private timer = 0;

  constructor(
    private versionId: string,
    private instrumentName: string,
    private semitones: number,
  ) {}

  /** Baja las notas y los sonidos; hay que esperarla antes de `play`. */
  async load(context: AudioContext) {
    if (!this.events) {
      this.events = apiFetch<{ events: MusicalEvent[] }>(
        `/v1/score-versions/${this.versionId}/events`,
        {},
        true,
      ).then((payload) => payload.events);
      this.events.catch(() => {
        this.events = null;
      });
    }
    this.notes = (await this.events)
      .filter((event) =>
        event.type === "note"
          ? event.pitch_midi !== null && event.pitch_midi !== undefined
          : event.type === "drum_hit" && DRUMS[event.drum_class ?? ""] !== undefined,
      )
      .sort((left, right) => left.time_seconds - right.time_seconds);
    if (this.context !== context || !this.instrument) {
      const smplr = await import("smplr");
      if (this.context !== context || !this.instrument) {
        this.close();
        this.context = context;
        this.instrument = openInstrument(smplr, context, this.instrumentName);
      }
    }
    const instrument = this.instrument;
    try {
      await instrument.ready;
    } catch (caught) {
      if (this.instrument === instrument) this.close();
      throw caught;
    }
  }

  /**
   * Toca desde un segundo de la canción. `clock` es el que se está mandando a la salida; las notas
   * ya empezadas no se tocan a medias.
   */
  play(from: number, speed: number, clock: () => number) {
    this.stop();
    const { context, instrument, notes } = this;
    if (!context || !instrument) return;
    instrument.output.volume = VOLUME;
    // Un solo punto de referencia: si no, cada nota bailaría lo que tarda en leerse el reloj.
    const zero = context.currentTime - clock() / speed;
    let next = notes.findIndex((note) => note.time_seconds >= from - 0.03);
    if (next < 0) return;
    const feed = () => {
      const limit = context.currentTime + AHEAD_SECONDS;
      for (; next < notes.length; next += 1) {
        const note = notes[next];
        const time = zero + note.time_seconds / speed;
        if (time > limit) return;
        const drum = note.type === "drum_hit" ? DRUMS[note.drum_class ?? ""] : undefined;
        this.stops.push(
          instrument.start({
            note: drum?.sample ?? transpose(note.pitch_midi as number, this.semitones),
            time: Math.max(time, context.currentTime),
            duration: Math.max(0.05, note.duration_seconds / speed),
            velocity: Math.max(1, Math.min(127, note.velocity ?? 80)),
          }),
        );
      }
    };
    feed();
    this.timer = window.setInterval(feed, 250);
  }

  stop() {
    window.clearInterval(this.timer);
    for (const stop of this.stops) {
      try {
        stop(this.context?.currentTime);
      } catch {
        // Ya había acabado.
      }
    }
    this.stops = [];
    if (!this.instrument) return;
    this.instrument.output.volume = 0;
    this.instrument.stop();
  }

  close() {
    this.stop();
    this.instrument?.dispose();
    this.instrument = null;
    this.context = null;
  }
}
