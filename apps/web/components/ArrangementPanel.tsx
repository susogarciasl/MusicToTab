"use client";

export interface ArrangementOptions {
  left: string;
  right: string;
  chords: string;
  melody: string;
  level: string;
  semitones: number;
  tempo: string;
  meter: string;
}

export interface Choice {
  value: string;
  label: string;
}

interface Props {
  options: ArrangementOptions;
  onChange: (options: ArrangementOptions) => void;
  hasPiano: boolean;
  hasGuitar: boolean;
}

const LEVELS: Choice[] = [
  { value: "easy", label: "Easy" },
  { value: "medium", label: "Medium" },
  { value: "hard", label: "Hard" },
  { value: "original", label: "As played" },
];
const RIGHT: Choice[] = [
  { value: "melody_chords", label: "Melody with chords below" },
  { value: "melody", label: "Melody only" },
  { value: "chords", label: "Chords only (accompany a singer)" },
  { value: "original", label: "Right hand of the recorded piano" },
];
const LEFT: Choice[] = [
  { value: "octaves_chords", label: "Low and high root + chords" },
  { value: "octaves", label: "Low and high root (octaves)" },
  { value: "root", label: "Chord root only" },
  { value: "bass", label: "Real bass line" },
  { value: "arpeggio", label: "Arpeggio" },
  { value: "original", label: "Left hand of the recorded piano" },
];
const CHORDS: Choice[] = [
  { value: "standard", label: "Standard · C = G C E" },
  { value: "simple", label: "Simplified · C = C E G" },
  { value: "original", label: "Original · as heard in the audio" },
];
const MELODY: Choice[] = [
  { value: "voice", label: "Voice" },
  { value: "voice_guitar", label: "Voice, guitar in the gaps" },
  { value: "guitar", label: "Guitar" },
  { value: "none", label: "None" },
];
const TEMPO: Choice[] = [
  { value: "auto", label: "Automatic" },
  { value: "half", label: "Half the detected tempo" },
  { value: "keep", label: "Exactly as detected" },
];

export const METERS: Choice[] = [
  { value: "auto", label: "Automatic" },
  { value: "4/4", label: "4/4" },
  { value: "3/4", label: "3/4 · waltz" },
  { value: "6/8", label: "6/8" },
  { value: "5/4", label: "5/4" },
  { value: "7/4", label: "7/4" },
];

const PRESETS: { id: string; label: string; hint: string; options: Partial<ArrangementOptions> }[] = [
  {
    id: "solo",
    label: "PLAY IT ALONE",
    hint: "Melody, chords and bass: the song is recognizable",
    options: {
      left: "octaves_chords",
      right: "melody_chords",
      chords: "standard",
      melody: "voice",
      level: "medium",
    },
  },
  {
    id: "accompany",
    label: "ACCOMPANY",
    hint: "Chords and bass for someone who sings",
    options: { left: "bass", right: "chords", chords: "standard", melody: "none", level: "medium" },
  },
  {
    id: "original",
    label: "ORIGINAL PIANO",
    hint: "What the piano plays in the recording",
    options: { left: "original", right: "original", melody: "none", level: "original" },
  },
];

export const ARRANGEMENT_DEFAULTS: ArrangementOptions = {
  left: "octaves_chords",
  right: "melody_chords",
  chords: "standard",
  melody: "voice",
  level: "medium",
  semitones: 0,
  tempo: "auto",
  meter: "auto",
};

export function semitoneLabel(semitones: number): string {
  if (semitones === 0) return "Original key";
  const tones = Math.abs(semitones) / 2;
  return `${semitones > 0 ? "+" : "−"}${tones} ${tones === 1 ? "tone" : "tones"}`;
}

/** Las opciones en una línea, para no tener que desplegarlas. */
export function describeArrangement(options: ArrangementOptions): string {
  const label = (choices: Choice[], value: string) =>
    choices.find((choice) => choice.value === value)?.label ?? value;
  return [
    label(LEVELS, options.level),
    label(RIGHT, options.right),
    semitoneLabel(options.semitones),
  ].join(" · ");
}

export function Field({
  label,
  value,
  choices,
  onChange,
  disabled = false,
}: {
  label: string;
  value: string;
  choices: Choice[];
  onChange: (value: string) => void;
  disabled?: boolean;
}) {
  return (
    <label className="studio-field arrangement-field">
      <span>{label}</span>
      <select value={value} disabled={disabled} onChange={(event) => onChange(event.target.value)}>
        {choices.map((choice) => (
          <option key={choice.value} value={choice.value}>
            {choice.label}
          </option>
        ))}
      </select>
    </label>
  );
}

export default function ArrangementPanel({
  options,
  onChange,
  hasPiano,
  hasGuitar,
}: Props) {
  const set = (change: Partial<ArrangementOptions>) => onChange({ ...options, ...change });

  const needsMelody = options.right === "melody" || options.right === "melody_chords";
  const usesChords = options.right === "melody_chords" || options.right === "chords";
  const melodies = MELODY.filter(
    (choice) =>
      (choice.value !== "none" || !needsMelody) && (choice.value !== "guitar" || hasGuitar),
  );
  const available = (choices: Choice[]) =>
    choices.filter((choice) => choice.value !== "original" || hasPiano);

  function changeRight(right: string) {
    const wantsMelody = right === "melody" || right === "melody_chords";
    set({
      right,
      melody:
        wantsMelody && options.melody === "none"
          ? "voice"
          : right === "chords"
            ? "none"
            : options.melody,
    });
  }

  return (
    <div className="arrangement-panel">
      <div className="arrangement-presets" role="group" aria-label="Presets">
        {PRESETS.filter((preset) => preset.id !== "original" || hasPiano).map((preset) => {
          const active = Object.entries(preset.options).every(
            ([key, value]) => options[key as keyof ArrangementOptions] === value,
          );
          return (
            <button
              key={preset.id}
              type="button"
              className={active ? "is-active" : ""}
              aria-pressed={active}
              onClick={() => set(preset.options)}
            >
              <strong>{preset.label}</strong>
              <small>{preset.hint}</small>
            </button>
          );
        })}
      </div>
      <Field
        label="DIFFICULTY"
        value={options.level}
        choices={LEVELS}
        onChange={(level) => set({ level })}
      />
      <Field
        label="RIGHT HAND"
        value={options.right}
        choices={available(RIGHT)}
        onChange={changeRight}
      />
      {options.right !== "chords" && (
        <Field
          label="MELODY FROM"
          value={options.melody}
          choices={melodies}
          onChange={(melody) => set({ melody })}
        />
      )}
      {usesChords && (
        <Field
          label="CHORD SHAPE"
          value={options.chords}
          choices={CHORDS}
          onChange={(chords) => set({ chords })}
        />
      )}
      <Field
        label="LEFT HAND"
        value={options.left}
        choices={available(LEFT)}
        onChange={(left) => set({ left })}
      />
      <label className="studio-field arrangement-field arrangement-transpose">
        <span>
          TRANSPOSE <output>{semitoneLabel(options.semitones)}</output>
        </span>
        <input
          type="range"
          min={-6}
          max={6}
          step={1}
          value={options.semitones}
          aria-label="Transpose the score in semitones"
          aria-valuetext={semitoneLabel(options.semitones)}
          onChange={(event) => set({ semitones: Number(event.target.value) })}
        />
      </label>
      <Field
        label="TEMPO"
        value={options.tempo}
        choices={TEMPO}
        onChange={(tempo) => set({ tempo })}
      />
      <Field
        label="TIME SIGNATURE"
        value={options.meter}
        choices={METERS}
        onChange={(meter) => set({ meter })}
      />
    </div>
  );
}
