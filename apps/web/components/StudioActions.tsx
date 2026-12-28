"use client";

import type { RequestSeed } from "../lib/want";

export interface SongStage {
  id: string;
  label: string;
  state: "done" | "working" | "missing";
  /** Lo hecho se abre; lo que falta se pide. */
  onSelect: () => void;
}

/** Siempre a la vista: qué quiero ahora, qué quiero cambiar y hasta dónde está la canción. */
export default function StudioActions({
  stages,
  onRequest,
}: {
  stages: SongStage[];
  onRequest: (seed: RequestSeed) => void;
}) {
  return (
    <div className="studio-actions">
      <button type="button" className="studio-want" onClick={() => onRequest({ mode: "want" })}>
        <i aria-hidden="true">+</i> Now I want…
      </button>
      <button type="button" className="studio-change" onClick={() => onRequest({ mode: "change" })}>
        <i aria-hidden="true">✎</i> I want to change…
      </button>
      <ol className="studio-stages" aria-label="What this song already has">
        {stages.map((stage) => (
          <li key={stage.id}>
            <button type="button" className={`is-${stage.state}`} onClick={stage.onSelect}>
              <i aria-hidden="true">{stage.state === "done" ? "✓" : stage.state === "working" ? "◷" : "+"}</i>
              {stage.label}
              <span className="sr-only">
                {stage.state === "done" ? ", ready" : stage.state === "working" ? ", in progress" : ", not yet"}
              </span>
            </button>
          </li>
        ))}
      </ol>
    </div>
  );
}
