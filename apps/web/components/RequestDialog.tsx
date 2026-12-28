"use client";

import { useEffect, useMemo, useState } from "react";
import { apiFetch } from "../lib/api";
import { useModalFocusTrap } from "../lib/modal-focus";
import {
  durationLabel,
  SOURCE_LABELS,
  type Goal,
  type Plan,
  type RequestSeed,
  type WantBody,
} from "../lib/want";
import ArrangementPanel, {
  ARRANGEMENT_DEFAULTS,
  describeArrangement,
  Field,
  METERS,
  type ArrangementOptions,
} from "./ArrangementPanel";
import type { StudioJob } from "./JobCenter";

export interface PianoVersion {
  trackId: string;
  label: string;
  options: ArrangementOptions | null;
}

export interface PreviousVersion {
  trackId: string;
  label: string;
  versionId: string;
  createdAt: string | null;
}

interface Props {
  projectId: string;
  seed: RequestSeed;
  stems: Set<string>;
  hasNotes: boolean;
  hasPiano: boolean;
  hasGuitar: boolean;
  meters: string[];
  pianoVersions: PianoVersion[];
  previousVersions: PreviousVersion[];
  onRequested: (jobs: StudioJob[], body: WantBody) => void;
  onRestore: (version: PreviousVersion) => Promise<void>;
  onOpenResult: (goal: Goal) => void;
  onSwitch: (seed: RequestSeed) => void;
  onClose: () => void;
}

type Choice = Goal | "previous";

const WANTS: { id: Goal; title: string; hint: string }[] = [
  { id: "piano", title: "Play it on the piano", hint: "A score made for two hands, as easy as you need" },
  { id: "notes", title: "The score of an instrument", hint: "What each instrument plays: notes, score and MIDI" },
  { id: "stems", title: "The separated tracks", hint: "Voice, piano, bass, drums, guitar and the rest" },
];

export default function RequestDialog({
  projectId,
  seed,
  stems,
  hasNotes,
  hasPiano,
  hasGuitar,
  meters,
  pianoVersions,
  previousVersions,
  onRequested,
  onRestore,
  onOpenResult,
  onSwitch,
  onClose,
}: Props) {
  const changing = seed.mode === "change";
  const changes: { id: Choice; title: string; hint: string }[] = [
    ...(pianoVersions.length > 0
      ? [{ id: "piano" as const, title: "A piano version", hint: "Difficulty, hands, key, time signature" }]
      : []),
    ...(hasNotes
      ? [
          {
            id: "meter" as const,
            title: "The time signature",
            hint: `Now ${meters.join(", ") || "4/4"} · rewrites the scores in seconds`,
          },
          { id: "notes" as const, title: "The notes of an instrument", hint: "Get them again, or from another track" },
        ]
      : []),
    ...(stems.size > 0
      ? [{ id: "stems" as const, title: "The separated tracks", hint: "Separate again, or split the guitars" }]
      : []),
    ...(previousVersions.length > 0
      ? [{ id: "previous" as const, title: "Go back to what I had", hint: "The version before the last change" }]
      : []),
  ];
  const choices = changing ? changes : WANTS;

  const [choice, setChoice] = useState<Choice | null>(
    seed.goal ?? (changing ? (changes[0]?.id ?? null) : "piano"),
  );
  const [trackId, setTrackId] = useState(seed.trackId ?? pianoVersions.at(-1)?.trackId ?? "");
  const edited = pianoVersions.find((version) => version.trackId === trackId);
  const [arrangement, setArrangement] = useState<ArrangementOptions>({
    ...ARRANGEMENT_DEFAULTS,
    ...(changing ? edited?.options : null),
  });
  const [quick, setQuick] = useState(false);
  const [source, setSource] = useState(seed.source ?? "mix");
  const [backend, setBackend] = useState(seed.backend ?? "muscriptor");
  const [meter, setMeter] = useState("auto");
  const [splitGuitars, setSplitGuitars] = useState(seed.splitGuitars ?? false);
  const [again, setAgain] = useState(false);
  const [adjusting, setAdjusting] = useState(changing);
  const [plan, setPlan] = useState<Plan | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const dialogRef = useModalFocusTrap<HTMLElement>(true, onClose);

  const needsVoice =
    ["melody", "melody_chords"].includes(arrangement.right) &&
    arrangement.melody.startsWith("voice");
  const asksForVoice = needsVoice && !stems.has("vocals");
  // Dividir guitarras no repite la separación, y cambiar algo ya hecho sí la repite.
  const redo = again || (changing && (choice === "notes" || (choice === "stems" && !splitGuitars)));

  const body = useMemo<WantBody | null>(() => {
    if (choice === "piano") {
      if (changing && !trackId) return null;
      return {
        goal: "piano",
        arrangement,
        use_vocals: !(asksForVoice && quick),
        ...(changing ? { track_id: trackId } : {}),
      };
    }
    if (choice === "notes") {
      return { goal: "notes", source, meter, redo, backend: source === "piano" ? backend : "muscriptor" };
    }
    if (choice === "stems") return { goal: "stems", split_guitars: splitGuitars, redo };
    if (choice === "meter") return { goal: "meter", meter };
    return null;
  }, [arrangement, asksForVoice, backend, changing, choice, meter, quick, redo, source, splitGuitars, trackId]);

  useEffect(() => {
    setProblem(null);
    if (!body) {
      setPlan(null);
      return;
    }
    let stale = false;
    const timer = window.setTimeout(() => {
      apiFetch<Plan>(
        `/v1/projects/${projectId}/plan`,
        { method: "POST", body: JSON.stringify(body) },
        true,
      )
        .then((next) => {
          if (!stale) setPlan(next);
        })
        .catch((caught: unknown) => {
          if (stale) return;
          setPlan(null);
          setProblem(caught instanceof Error ? caught.message : "Could not work out the steps");
        });
    }, 150);
    return () => {
      stale = true;
      window.clearTimeout(timer);
    };
  }, [body, projectId]);

  function pick(next: Choice) {
    setChoice(next);
    setAgain(false);
    setPlan(null);
  }

  async function send(request: WantBody) {
    setSending(true);
    setProblem(null);
    try {
      const { jobs } = await apiFetch<{ jobs: StudioJob[] }>(
        `/v1/projects/${projectId}/requests`,
        { method: "POST", body: JSON.stringify(request) },
        true,
      );
      onRequested(jobs, request);
    } catch (caught) {
      setProblem(caught instanceof Error ? caught.message : "Could not start");
      setSending(false);
    }
  }

  const todo = plan?.steps.filter((step) => step.status !== "done") ?? [];
  const replaced = todo.filter((step) => step.replaces?.length);
  const losesAudio = replaced.some((step) => step.kind.endsWith("separation"));
  const alreadyComing = todo.length > 0 && todo.every((step) => step.status === "queued");
  const time = plan?.seconds ? durationLabel(plan.seconds) : null;
  const verb = changing ? "Change it" : "Create it";
  const tracksToRead = Object.keys(SOURCE_LABELS).filter(
    (name) =>
      name === "mix" || name === source || (stems.size > 0 ? stems.has(name) : !name.includes("_")),
  );

  return (
    <div
      className="request-backdrop"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <section
        ref={dialogRef}
        className="request-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="request-title"
      >
        <header>
          <h2 id="request-title">{changing ? "I want to change…" : "Now I want…"}</h2>
          <button type="button" aria-label="Close" onClick={onClose}>×</button>
        </header>

        <div className="request-body">
          {choices.length === 0 ? (
            <p className="request-note">
              There is nothing to change yet.{" "}
              <button type="button" className="request-link" onClick={() => onSwitch({ mode: "want" })}>
                Create something first
              </button>
            </p>
          ) : (
            <div className="request-choices" role="radiogroup" aria-label={changing ? "What to change" : "What you want"}>
              {choices.map((item) => (
                <label key={item.id} className={choice === item.id ? "is-active" : ""}>
                  <input
                    type="radio"
                    name="request-choice"
                    checked={choice === item.id}
                    onChange={() => pick(item.id)}
                  />
                  <strong>{item.title}</strong>
                  <small>{item.hint}</small>
                </label>
              ))}
            </div>
          )}

          {choice === "piano" && changing && pianoVersions.length > 1 && (
            <Field
              label="Which version"
              value={trackId}
              choices={pianoVersions.map((version) => ({ value: version.trackId, label: version.label }))}
              onChange={(next) => {
                setTrackId(next);
                const options = pianoVersions.find((version) => version.trackId === next)?.options;
                setArrangement({ ...ARRANGEMENT_DEFAULTS, ...options });
              }}
            />
          )}

          {choice === "piano" && (
            <details className="request-adjust" open={adjusting} onToggle={(event) => setAdjusting(event.currentTarget.open)}>
              <summary>
                <strong>Adjust</strong>
                <small>{describeArrangement(arrangement)}</small>
              </summary>
              <ArrangementPanel
                options={arrangement}
                onChange={setArrangement}
                hasPiano={hasPiano}
                hasGuitar={hasGuitar}
              />
            </details>
          )}
          {choice === "piano" && asksForVoice && (
            <label className="request-check">
              <input type="checkbox" checked={quick} onChange={(event) => setQuick(event.target.checked)} />
              <span>
                <strong>Quicker, without separating the voice</strong>
                <small>The melody will be less accurate</small>
              </span>
            </label>
          )}

          {choice === "notes" && (
            <>
              <Field
                label="From"
                value={source}
                choices={tracksToRead.map((name) => ({ value: name, label: SOURCE_LABELS[name] }))}
                onChange={(next) => { setSource(next); setAgain(false); }}
              />
              {source === "piano" && (
                <label className="request-check">
                  <input
                    type="checkbox"
                    checked={backend === "high_resolution_piano"}
                    onChange={(event) => setBackend(event.target.checked ? "high_resolution_piano" : "muscriptor")}
                  />
                  <span>
                    <strong>Use the specialized piano model</strong>
                    <small>Trained only with solo piano</small>
                  </span>
                </label>
              )}
              <Field label="Time signature" value={meter} choices={METERS} onChange={setMeter} />
            </>
          )}
          {choice === "meter" && (
            <Field label="Time signature" value={meter} choices={METERS} onChange={setMeter} />
          )}
          {choice === "stems" && (
            <label className="request-check">
              <input type="checkbox" checked={splitGuitars} onChange={(event) => setSplitGuitars(event.target.checked)} />
              <span>
                <strong>Split the guitar into lead and rhythm</strong>
                <small>One more step after separating</small>
              </span>
            </label>
          )}

          {choice === "previous" && (
            <ul className="request-previous">
              {previousVersions.map((version) => (
                <li key={version.trackId}>
                  <span>
                    <strong>{version.label}</strong>
                    {version.createdAt && <small>From {new Date(version.createdAt).toLocaleString()}</small>}
                  </span>
                  <button
                    type="button"
                    disabled={sending}
                    onClick={() => {
                      setSending(true);
                      void onRestore(version).finally(() => setSending(false));
                    }}
                  >
                    Go back to it
                  </button>
                </li>
              ))}
            </ul>
          )}

          {plan && plan.steps.length > 0 && (
            <div className="request-plan">
              <h3>{plan.complete ? "You already have it" : "What will be done"}</h3>
              <ol>
                {plan.steps.map((step, index) => (
                  <li key={index} className={`is-${step.status}`}>
                    <i aria-hidden="true">{step.status === "done" ? "✓" : step.status === "queued" ? "◷" : index + 1}</i>
                    <span>{step.label}</span>
                    <small>
                      {step.status === "done"
                        ? "Ready"
                        : step.status === "queued"
                          ? "Already on its way"
                          : step.seconds
                            ? durationLabel(step.seconds)
                            : ""}
                    </small>
                  </li>
                ))}
              </ol>
              {plan.complete && (
                <label className="request-check">
                  <input type="checkbox" checked={again} onChange={(event) => setAgain(event.target.checked)} />
                  <span><strong>Do it again anyway</strong></span>
                </label>
              )}
              {replaced.length > 0 && (
                <p className="request-warning">
                  This replaces: {[...new Set(replaced.flatMap((step) => step.replaces ?? []))].join(", ")}.{" "}
                  {losesAudio
                    ? "The current audio tracks are not kept."
                    : "You can go back to the current version afterwards."}
                </p>
              )}
              {choice === "meter" && pianoVersions.length > 0 && (
                <p className="request-note">Your piano versions stay as they are until you update them.</p>
              )}
              {plan.waits && !plan.complete && (
                <p className="request-note">It will start when the current work finishes.</p>
              )}
            </div>
          )}
          {problem && <p className="studio-inline-error" role="alert">{problem}</p>}
        </div>

        <footer>
          <button type="button" className="request-cancel" onClick={onClose}>
            {seed.firstTime ? "Not now" : "Cancel"}
          </button>
          {changing && choice === "piano" && body && (
            <button
              type="button"
              className="request-secondary"
              disabled={sending || !plan}
              onClick={() => void send({ ...body, track_id: undefined })}
            >
              Save as another version
            </button>
          )}
          {choice && choice !== "previous" && (
            plan?.complete && !redo ? (
              <button type="button" className="request-main" onClick={() => onOpenResult(choice)}>Open it</button>
            ) : (
              <button
                type="button"
                className="request-main"
                disabled={sending || !plan || !body || alreadyComing}
                onClick={() => body && void send(body)}
              >
                {sending ? "Starting…" : alreadyComing ? "Already on its way" : `${verb}${time ? ` · ${time}` : ""}`}
              </button>
            )
          )}
        </footer>
      </section>
    </div>
  );
}
