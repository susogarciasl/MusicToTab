"use client";

import { useEffect, useMemo, useState } from "react";
import PianoKeyboardPlayer from "./PianoKeyboardPlayer";

export interface PlayerTrackOption {
  trackId: string;
  versionId: string;
  instrument: string;
  sourceInstrument?: string | null;
  label: string;
  revision: number;
  nEvents: number;
  isArrangement?: boolean;
}

interface Props {
  tracks: PlayerTrackOption[];
}

export default function SelectableTrackPlayer({ tracks }: Props) {
  const signature = tracks.map((track) => track.versionId).join("|");
  const [selectedId, setSelectedId] = useState(tracks[0]?.versionId ?? "");
  const selected = useMemo(
    () => tracks.find((track) => track.versionId === selectedId) ?? tracks[0],
    [selectedId, tracks],
  );

  useEffect(() => {
    if (!tracks.some((track) => track.versionId === selectedId)) {
      setSelectedId(tracks[0]?.versionId ?? "");
    }
  }, [selectedId, signature, tracks]);

  if (!selected) return null;

  return (
    <div className="track-playback-option piano-player-option">
      <strong>Play (MIDI) · keyboard</strong>
      <label className="field" style={{ margin: "8px 0" }}>
        <span>Track to play</span>
        <select value={selected.versionId} onChange={(event) => setSelectedId(event.target.value)}>
          {tracks.map((track) => (
            <option key={track.versionId} value={track.versionId}>
              {track.label} · revision {track.revision} · {track.nEvents} events
            </option>
          ))}
        </select>
      </label>
      <span className="track-playback-hint">
        Changing tracks stops the previous one and loads its instrument, notes, and downloads.
      </span>
      <PianoKeyboardPlayer
        key={`${selected.versionId}-keyboard`}
        versionId={selected.versionId}
        instrument={selected.instrument}
      />
    </div>
  );
}
