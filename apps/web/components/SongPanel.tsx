"use client";

import { useState, type ReactNode } from "react";
import { downloadScorePdf } from "../lib/engraving";
import type { RequestSeed } from "../lib/want";

export interface SongScore {
  trackId: string;
  versionId: string;
  label: string;
  outdated: boolean;
  canPlay: boolean;
}

interface Props {
  filename: string | null;
  duration: number | null;
  pianoVersions: SongScore[];
  instruments: SongScore[];
  audioTracks: string[];
  onRequest: (seed: RequestSeed) => void;
  onOpen: (score: SongScore) => void;
  onPlayAlong: (score: SongScore) => void;
  onUpdate: (score: SongScore) => void;
  onOpenMixer: () => void;
}

function ScoreRow({
  score,
  onOpen,
  onPlayAlong,
  children,
}: {
  score: SongScore;
  onOpen: () => void;
  onPlayAlong: () => void;
  children?: ReactNode;
}) {
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function savePdf() {
    setSaving(true);
    setError(null);
    try {
      await downloadScorePdf(score.versionId, score.label);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Could not make the PDF");
    } finally {
      setSaving(false);
    }
  }

  return (
    <li className="song-row">
      <strong title={score.label}>{score.label}</strong>
      <div className="song-actions">
        {score.canPlay && (
          <button type="button" className="is-main" aria-label={`Play along with ${score.label}`} onClick={onPlayAlong}>
            ▶ Play along
          </button>
        )}
        <button type="button" aria-label={`Download the PDF of ${score.label}`} disabled={saving} onClick={() => void savePdf()}>
          {saving ? "Making PDF…" : "PDF"}
        </button>
        <button type="button" aria-label={`Open ${score.label}`} onClick={onOpen}>Open</button>
        {children}
      </div>
      {error && <p className="studio-inline-error">{error}</p>}
    </li>
  );
}

export default function SongPanel({
  filename,
  duration,
  pianoVersions,
  instruments,
  audioTracks,
  onRequest,
  onOpen,
  onPlayAlong,
  onUpdate,
  onOpenMixer,
}: Props) {
  const minutes = duration
    ? `${Math.floor(duration / 60)}:${String(Math.floor(duration % 60)).padStart(2, "0")}`
    : null;
  return (
    <div className="song-panel">
      <p className="song-file">
        <strong title={filename ?? undefined}>{filename ?? "Original audio"}</strong>
        {minutes && <span>{minutes}</span>}
      </p>

      <section aria-labelledby="song-piano">
        <h2 id="song-piano">Piano versions</h2>
        {pianoVersions.length > 0 && (
          <ul>
            {pianoVersions.map((score) => (
              <ScoreRow key={score.trackId} score={score} onOpen={() => onOpen(score)} onPlayAlong={() => onPlayAlong(score)}>
                <button
                  type="button"
                  aria-label={`Change ${score.label}`}
                  onClick={() => onRequest({ mode: "change", goal: "piano", trackId: score.trackId })}
                >
                  Change
                </button>
                {score.outdated && (
                  <span className="song-outdated">
                    The notes have changed since
                    <button type="button" aria-label={`Update ${score.label}`} onClick={() => onUpdate(score)}>Update</button>
                  </span>
                )}
              </ScoreRow>
            ))}
          </ul>
        )}
        <button type="button" className="song-add" onClick={() => onRequest({ mode: "want", goal: "piano" })}>
          + {pianoVersions.length > 0 ? "Another piano version" : "Make a piano version"}
        </button>
      </section>

      <section aria-labelledby="song-instruments">
        <h2 id="song-instruments">Score of each instrument</h2>
        {instruments.length > 0 && (
          <ul>
            {instruments.map((score) => (
              <ScoreRow key={score.trackId} score={score} onOpen={() => onOpen(score)} onPlayAlong={() => onPlayAlong(score)} />
            ))}
          </ul>
        )}
        <button type="button" className="song-add" onClick={() => onRequest({ mode: "want", goal: "notes" })}>
          + {instruments.length > 0 ? "Get the notes of another track" : "Get the notes and scores"}
        </button>
      </section>

      <section aria-labelledby="song-audio">
        <h2 id="song-audio">Separated tracks</h2>
        {audioTracks.length > 0 ? (
          <>
            <p>{audioTracks.join(" · ")}</p>
            <button type="button" className="song-add" onClick={onOpenMixer}>Open the mixer</button>
          </>
        ) : (
          <button type="button" className="song-add" onClick={() => onRequest({ mode: "want", goal: "stems" })}>
            + Separate voice and instruments
          </button>
        )}
      </section>
    </div>
  );
}
