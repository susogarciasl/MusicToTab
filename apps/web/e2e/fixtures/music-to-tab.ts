import type { Page, Route } from "@playwright/test";

export const PROJECT_ID = "11111111-1111-4111-8111-111111111111";
export const CREATED_PROJECT_ID = "22222222-2222-4222-8222-222222222222";

const AUDIO_URL = "http://127.0.0.1:3100/fixtures/silence.wav";
const FIXED_AUDIO_ID = "asset-original-0001";
const now = "2026-08-28T10:00:00.000Z";

export const project = {
  id: PROJECT_ID,
  title: "Proyecto responsive con un nombre deliberadamente largo",
  status: "ready",
  created_at: now,
  settings: {
    fixed_audio_asset_id: FIXED_AUDIO_ID,
    analytics_consent: false,
  },
};

const stems = ["vocals", "piano", "bass", "drums", "guitar", "other"];

export const assets = [
  {
    id: FIXED_AUDIO_ID,
    kind: "original",
    status: "ready",
    original_filename:
      "Grabación de ensayo con un nombre de archivo especialmente largo para comprobar truncado.mp3",
    stem_name: null,
    duration_seconds: 248.4,
    parent_asset_id: null,
    download_url: AUDIO_URL,
    meta: {},
  },
  ...stems.map((stem, index) => ({
    id: `asset-stem-${index + 1}`,
    kind: "stem",
    status: "ready",
    original_filename: `${stem}.wav`,
    stem_name: stem,
    duration_seconds: 248.4,
    parent_asset_id: FIXED_AUDIO_ID,
    download_url: AUDIO_URL,
    meta: { transcription_engine: "separation", model: "bs_roformer_sw_6s" },
  })),
];

/** Un tono distinto por pista, para saber cuáles se oyen. */
export const TONES: Record<string, number> = Object.fromEntries(
  assets.map((asset, index) => [asset.stem_name ?? "original", 300 + index * 200]),
);
const TONE_RATE = 16_000;

/** WAV PCM de 16 bits tan largo como la canción; solo se calcula el trozo pedido. */
function toneBytes(hz: number, from: number, to: number, speed: number, silent: number): Buffer {
  const size = Math.round((assets[0].duration_seconds / speed) * TONE_RATE) * 2;
  const head = Buffer.alloc(44);
  head.write("RIFF", 0);
  head.writeUInt32LE(36 + size, 4);
  head.write("WAVEfmt ", 8);
  head.writeUInt32LE(16, 16);
  head.writeUInt16LE(1, 20);
  head.writeUInt16LE(1, 22);
  head.writeUInt32LE(TONE_RATE, 24);
  head.writeUInt32LE(TONE_RATE * 2, 28);
  head.writeUInt16LE(2, 32);
  head.writeUInt16LE(16, 34);
  head.write("data", 36);
  head.writeUInt32LE(size, 40);
  const end = Math.min(to, 43 + size);
  const out = Buffer.alloc(end - from + 1);
  for (let byte = from; byte <= end; byte += 1) {
    if (byte < 44) out[byte - from] = head[byte];
    else {
      const frame = (byte - 44) >> 1;
      const level = frame < silent * TONE_RATE ? 0 : 3_000;
      const value = Math.round(Math.sin((2 * Math.PI * hz * frame) / TONE_RATE) * level) & 0xffff;
      out[byte - from] = byte % 2 === 0 ? value & 0xff : value >> 8;
    }
  }
  return out;
}

/** Lo que suena la partitura, sea la nota que sea: no coincide con ninguna pista. */
export const SCORE_TONE = 400;

/** Sonidos de instrumento como los que se bajan de verdad, todos con el mismo tono. */
function soundfont(): string {
  const wav = toneBytes(SCORE_TONE, 0, 43 + TONE_RATE * 2 * 4, 1, 0);
  wav.writeUInt32LE(wav.length - 44, 40);
  const sample = `data:audio/wav;base64,${wav.toString("base64")}`;
  const names = ["C", "Db", "D", "Eb", "E", "F", "Gb", "G", "Ab", "A", "Bb", "B"];
  const notes = [2, 3, 4, 5, 6].flatMap((octave) => names.map((name) => `"${name}${octave}": "${sample}",`));
  return `MIDI.Soundfont.test = {\n${notes.join("\n")}\n}`;
}

/** Segundo en el que entra cada pista; las demás, desde el principio. */
export const ENTRIES: Record<string, number> = { bass: 2, guitar: 12, drums: 20 };

const instruments = [
  "voice",
  "acoustic_piano",
  "bass",
  "drums",
  "guitar",
  "flutes",
  "brass_section",
];

export const tracks = instruments.map((instrument, index) => ({
  id: `track-${index + 1}`,
  instrument,
  source_type: "transcription_muscriptor",
  model_ref: "muscriptor-medium",
  tuning: instrument === "guitar" ? ["E2", "A2", "D3", "G3", "B3", "E4"] : null,
  versions: [
    {
      id: `version-${index + 1}`,
      revision: 1,
      n_events: 4,
      parameters: { transcription_engine: "muscriptor" },
      created_at: now,
    },
  ],
}));

interface FixtureJob {
  job_id: string;
  kind: string;
  label?: string;
  plan?: { id: string; step: number; total: number; held: boolean } | null;
  state: string;
  cancel_requested: boolean;
  stage: string | null;
  detail: string | null;
  progress: number;
  retries: number;
  error: string | null;
  estimated_stages: string[];
  stage_results: Record<string, unknown>;
  compute_boot_id: string | null;
  compute_phase: string | null;
  compute_timeline: unknown[];
  created_at: string | null;
  updated_at: string | null;
}

export const jobs: FixtureJob[] = [
  {
    job_id: "job-active-0001",
    kind: "transcription",
    state: "waiting_for_compute",
    cancel_requested: false,
    stage: "preprocess",
    detail: "Preparing the work session…",
    progress: 18,
    retries: 0,
    error: null,
    estimated_stages: ["preprocess", "transcribe", "publish"],
    stage_results: {},
    compute_boot_id: "boot-0001",
    compute_phase: "activation_sent",
    compute_timeline: [],
    created_at: "2026-08-28T09:58:00.000Z",
    updated_at: now,
  },
  {
    job_id: "job-completed-0002",
    kind: "separation",
    state: "completed",
    cancel_requested: false,
    stage: "publish",
    detail: null,
    progress: 100,
    retries: 0,
    error: null,
    estimated_stages: ["preprocess", "separate", "publish"],
    stage_results: { preprocess: {}, separate: {}, publish: {} },
    compute_boot_id: "boot-0000",
    compute_phase: "inference_started",
    compute_timeline: [],
    created_at: "2026-08-28T09:50:00.000Z",
    updated_at: "2026-08-28T09:54:20.000Z",
  },
  {
    job_id: "job-failed-0003",
    kind: "transcription",
    state: "failed",
    cancel_requested: false,
    stage: "transcribe",
    detail: null,
    progress: 66,
    retries: 1,
    error: "Synthetic failure used to validate the recovery design.",
    estimated_stages: ["preprocess", "transcribe", "publish"],
    stage_results: { preprocess: {} },
    compute_boot_id: "boot-0000",
    compute_phase: "inference_started",
    compute_timeline: [],
    created_at: "2026-08-28T09:40:00.000Z",
    updated_at: "2026-08-28T09:43:00.000Z",
  },
];

export const capabilities = {
  policy: { strict_default: true, fallback_requires_opt_in: true },
  profiles: {
    fast: { available: true },
    quality: {
      available: true,
      separation: {
        model: "bs_roformer_sw_6s",
        version: "test",
        device: { type: "cuda" },
        stems,
      },
    },
  },
  transcription_engines: {
    muscriptor: {
      available: true,
      configured: true,
      reason: null,
      model: "medium",
      device: "cuda",
    },
  },
};

function scoreEvents(versionId: string) {
  const trackIndex = Math.max(0, Number(versionId.split("-").at(-1)) - 1);
  const basePitch = 48 + trackIndex * 3;
  const isDrums = instruments[trackIndex] === "drums";
  return {
    events: Array.from({ length: 4 }, (_, index) => ({
      id: `${versionId}-event-${index + 1}`,
      type: isDrums ? "drum_hit" : "note",
      time_seconds: index * 0.75,
      duration_seconds: isDrums ? 0.1 : 0.55,
      pitch_midi: isDrums ? null : basePitch + index * 2,
      velocity: 58 + index * 12,
      drum_class: isDrums ? ["kick", "snare", "closed_hi_hat", "crash"][index] : null,
      tablature:
        instruments[trackIndex] === "guitar" || instruments[trackIndex] === "bass"
          ? { string: (index % 4) + 1, fret: index * 2 }
          : null,
      hand: instruments[trackIndex] === "acoustic_piano" ? (index < 2 ? "left" : "right") : null,
    })),
  };
}

const todo = (kind: string, label: string, seconds: number) => ({
  kind,
  label,
  seconds,
  status: "todo",
  replaces: [] as string[],
});

function plan(...steps: ReturnType<typeof todo>[]) {
  const seconds = steps.reduce((total, step) => total + step.seconds, 0);
  return { steps, complete: false, seconds, waits: false };
}

const plans: Record<string, ReturnType<typeof plan>> = {
  piano: plan(
    { ...todo("separation", "Separate the audio tracks", 0), status: "done" },
    todo("transcription", "Get the notes · full mix", 540),
    todo("arrangement", "Write the piano version", 5),
  ),
  notes: plan(todo("transcription", "Get the notes", 540)),
  stems: plan(todo("guitar_separation", "Split the guitars", 300)),
  meter: plan(todo("renotation", "Time signature · 3/4", 5)),
};

export const SCORE_BARS = 24;
/** Seguidos y en silencio: se imprimen juntos en un solo compás. */
const SILENT_BARS = [5, 6, 7, 8];

/** Compases de un segundo: la lectura avanza deprisa. */
const timeline = {
  numerator: 4,
  denominator: 4,
  pickup: 0,
  semitones: 0,
  bars: Array.from({ length: SCORE_BARS }, (_, index) => ({
    number: index + 1,
    points: [0, 1, 2, 3, 4].map((beat) => [beat, index + 0.5 + beat / 4]),
  })),
};

function scoreXml() {
  const notes = ["C", "E", "G", "E"]
    .map((step) => `<note><pitch><step>${step}</step><octave>4</octave></pitch><duration>1</duration><type>quarter</type></note>`)
    .join("");
  const silence = '<note><rest measure="yes"/><duration>4</duration></note>';
  const attributes =
    "<attributes><divisions>1</divisions><key><fifths>0</fifths></key><time><beats>4</beats><beat-type>4</beat-type></time><clef><sign>G</sign><line>2</line></clef></attributes>";
  const measures = Array.from(
    { length: SCORE_BARS },
    (_, index) => `<measure number="${index + 1}">${index === 0 ? attributes : ""}${SILENT_BARS.includes(index) ? silence : notes}</measure>`,
  ).join("");
  return `<?xml version="1.0" encoding="UTF-8"?><score-partwise version="3.1"><part-list><score-part id="P1"><part-name>Piano</part-name></score-part></part-list><part id="P1">${measures}</part></score-partwise>`;
}

/** Con un tresillo marcado en la tablatura del segundo compás, que descuadra el grabado. */
function tablatureXml() {
  const tab = "<technical><string>1</string><fret>0</fret></technical>";
  const note = (staff: number, duration: number, type: string, extra = "", marks = "") =>
    `<note><pitch><step>E</step><octave>5</octave></pitch><duration>${duration}</duration><voice>${staff}</voice><type>${type}</type>${extra}<staff>${staff}</staff>${staff === 2 || marks ? `<notations>${marks}${staff === 2 ? tab : ""}</notations>` : ""}</note>`;
  const rest = (staff: number, duration: number, type: string, extra = "") =>
    `<note><rest/><duration>${duration}</duration><voice>${staff}</voice><type>${type}</type>${extra}<staff>${staff}</staff></note>`;
  const triplet = "<time-modification><actual-notes>3</actual-notes><normal-notes>2</normal-notes></time-modification>";
  const plain = (staff: number) => note(staff, 24, "quarter").repeat(4);
  const broken = (staff: number) =>
    note(staff, 24, "quarter").repeat(2) +
    rest(staff, 8, "eighth", triplet) +
    note(staff, 8, "eighth", triplet, '<tuplet type="start" bracket="yes"/>') +
    rest(staff, 8, "eighth", triplet) +
    note(staff, 24, "quarter");
  const attributes =
    "<attributes><divisions>24</divisions><time><beats>4</beats><beat-type>4</beat-type></time><staves>2</staves><clef number=\"1\"><sign>G</sign><line>2</line></clef><clef number=\"2\"><sign>TAB</sign><line>5</line></clef><staff-details number=\"2\"><staff-lines>6</staff-lines></staff-details></attributes>";
  const measures = Array.from({ length: SCORE_BARS }, (_, index) => {
    const bar = index === 1 ? broken : plain;
    return `<measure number="${index + 1}">${index === 0 ? attributes : ""}${bar(1)}<backup><duration>96</duration></backup>${bar(2)}</measure>`;
  }).join("");
  return `<?xml version="1.0" encoding="UTF-8"?><score-partwise version="3.1"><part-list><score-part id="P1"><part-name>Guitar</part-name></score-part></part-list><part id="P1">${measures}</part></score-partwise>`;
}

async function fulfillJson(route: Route, value: unknown, status = 200) {
  await route.fulfill({
    status,
    contentType: "application/json",
    body: JSON.stringify(value),
  });
}

export async function installMusicToTabMocks(
  page: Page,
  options: { failUploadOnce?: boolean; initialJobs?: FixtureJob[]; expiredAudio?: boolean; tones?: { delay: number; entries?: boolean }; semitones?: number; tablature?: boolean } = {},
) {
  let uploadAttempts = 0;
  let expired = options.expiredAudio === true;
  let currentJobs = (options.initialJobs ?? jobs).map((job) => ({ ...job }));
  let currentTracks = tracks.map((track) => ({ ...track }));

  await page.route("**/fixtures/silence.wav", async (route) => {
    // Cabecera WAV PCM mono, 8 kHz y una muestra silenciosa.
    const wav = Buffer.from(
      "UklGRiYAAABXQVZFZm10IBAAAAABAAEAgB8AAEAfAAABAAgAZGF0YQIAAACAgA==",
      "base64",
    );
    await route.fulfill({ status: 200, contentType: "audio/wav", body: wav });
  });

  await page.route("https://gleitz.github.io/**", (route) =>
    route.fulfill({
      status: 200,
      contentType: "text/javascript",
      headers: { "Access-Control-Allow-Origin": "*" },
      body: soundfont(),
    }),
  );

  await page.route("**/fixtures/tone/*.wav", async (route) => {
    const name = new URL(route.request().url()).pathname.split("/").pop()!.replace(".wav", "").replace("%40", "@");
    const [track, , speed] = /^([^@~]+)(@shifted)?(?:~(\d+))?$/.exec(name)!.slice(1);
    const pace = Number(speed ?? 100) / 100;
    const [, from, to] = /bytes=(\d+)-(\d+)/.exec(route.request().headers().range ?? "")!;
    await new Promise((resolve) => setTimeout(resolve, options.tones?.delay ?? 0));
    await route
      .fulfill({
        status: 206,
        contentType: "audio/wav",
        // Transportada suena 100 Hz más arriba: no coincide con ninguna otra.
        body: toneBytes(
          TONES[track] + (name.includes("@shifted") ? 100 : 0),
          Number(from),
          Number(to),
          pace,
          options.tones?.entries ? (ENTRIES[track] ?? 0) / pace : 0,
        ),
      })
      .catch(() => undefined);
  });

  await page.route("**/fixtures/silence.wav.expired", (route) => {
    expired = false; // el siguiente que se pida ya vale
    return route.fulfill({ status: 403 });
  });

  await page.route("**/fixtures/upload/**", async (route) => {
    uploadAttempts += 1;
    await new Promise((resolve) => setTimeout(resolve, 250));
    if (options.failUploadOnce && uploadAttempts === 1) {
      await route.fulfill({ status: 500, body: "Synthetic upload failure" });
      return;
    }
    await route.fulfill({ status: 201, body: "" });
  });

  await page.route("**/mock-api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname.replace(/^\/mock-api/, "");
    const method = request.method();

    if (method === "OPTIONS") {
      await route.fulfill({ status: 204 });
      return;
    }
    if (method === "GET" && path === "/v1/auth/csrf") {
      await fulfillJson(route, { token: "fixture-csrf-token" });
      return;
    }
    if (method === "GET" && path === "/v1/projects") {
      await fulfillJson(route, [project]);
      return;
    }
    if (method === "POST" && path === "/v1/projects") {
      const body = request.postDataJSON() as { title?: string; analytics_consent?: boolean };
      await fulfillJson(route, {
        ...project,
        id: CREATED_PROJECT_ID,
        title: body.title ?? "Created project",
        settings: { analytics_consent: body.analytics_consent === true },
      }, 201);
      return;
    }
    if (method === "GET" && path === `/v1/projects/${CREATED_PROJECT_ID}`) {
      await fulfillJson(route, {
        ...project,
        id: CREATED_PROJECT_ID,
        title: "Mi ensayo final",
        settings: { fixed_audio_asset_id: "asset-created-0001", analytics_consent: true },
      });
      return;
    }
    if (method === "PATCH" && path === `/v1/projects/${PROJECT_ID}`) {
      const body = request.postDataJSON() as { title?: string };
      await fulfillJson(route, { ...project, title: body.title ?? project.title });
      return;
    }
    if (method === "DELETE" && (path === `/v1/projects/${PROJECT_ID}` || path === `/v1/projects/${CREATED_PROJECT_ID}`)) {
      await route.fulfill({ status: 204, body: "" });
      return;
    }
    if (method === "POST" && path === `/v1/projects/${CREATED_PROJECT_ID}/uploads`) {
      await new Promise((resolve) => setTimeout(resolve, 100));
      await fulfillJson(route, {
        asset_id: "asset-created-0001",
        upload_url: "http://127.0.0.1:3100/fixtures/upload/asset-created-0001",
        headers: { "Content-Type": "audio/mpeg" },
      }, 201);
      return;
    }
    if (method === "POST" && path === `/v1/projects/${CREATED_PROJECT_ID}/uploads/asset-created-0001/complete`) {
      await fulfillJson(route, { status: "ready" });
      return;
    }
    if (method === "GET" && path === `/v1/projects/${CREATED_PROJECT_ID}/assets`) {
      await fulfillJson(route, [{ ...assets[0], id: "asset-created-0001", parent_asset_id: null }]);
      return;
    }
    if (method === "GET" && path === `/v1/projects/${CREATED_PROJECT_ID}/jobs`) {
      await fulfillJson(route, []);
      return;
    }
    if (method === "GET" && path === `/v1/projects/${CREATED_PROJECT_ID}/tracks`) {
      await fulfillJson(route, []);
      return;
    }
    if (method === "GET" && path === `/v1/projects/${PROJECT_ID}`) {
      await fulfillJson(route, project);
      return;
    }
    const shifted = assets.find((asset) => path.endsWith(`/assets/${asset.id}/renditions`));
    if (method === "POST" && shifted) {
      const { semitones, tempo_percent: tempo } = request.postDataJSON() as { semitones: number; tempo_percent: number };
      const name = shifted.stem_name ?? "original";
      await new Promise((resolve) => setTimeout(resolve, options.tones?.delay ?? 0));
      await fulfillJson(route, {
        download_url: AUDIO_URL.replace(
          "silence",
          `tone/${name}${name === "drums" || semitones === 0 ? "" : "@shifted"}${tempo === 100 ? "" : `~${tempo}`}`,
        ),
      });
      return;
    }
    const drawn = assets.find((asset) => path.endsWith(`/assets/${asset.id}/waveform`));
    if (method === "GET" && drawn) {
      const silent = (ENTRIES[drawn.stem_name ?? ""] ?? 0) * 4;
      await fulfillJson(route, {
        step_seconds: 0.25,
        levels: Array.from({ length: 994 }, (_, index) => (index < silent ? -90 : -20)),
      });
      return;
    }
    if (method === "GET" && path === `/v1/projects/${PROJECT_ID}/assets`) {
      // Los enlaces dados al abrir la página ya no valen al ir a tocar.
      await fulfillJson(
        route,
        options.tones
          ? assets.map((asset) => ({
              ...asset,
              download_url: AUDIO_URL.replace("silence", `tone/${asset.stem_name ?? "original"}`),
            }))
          : expired ? assets.map((asset) => ({ ...asset, download_url: `${AUDIO_URL}.expired` })) : assets,
      );
      return;
    }
    if (method === "GET" && path === `/v1/projects/${PROJECT_ID}/jobs`) {
      await fulfillJson(route, currentJobs);
      return;
    }
    if (method === "GET" && path === `/v1/projects/${PROJECT_ID}/tracks`) {
      await fulfillJson(route, currentTracks);
      return;
    }
    if (method === "POST" && /^\/v1\/projects\/[^/]+\/plan$/.test(path)) {
      const body = request.postDataJSON() as { goal: string };
      await fulfillJson(route, plans[body.goal]);
      return;
    }
    if (method === "POST" && path === `/v1/projects/${PROJECT_ID}/requests`) {
      const body = request.postDataJSON() as { goal: string };
      const steps = plans[body.goal].steps.filter((step) => step.status === "todo");
      const created = steps.map((step, index) => ({
        ...jobs[0],
        job_id: `job-request-${index + 1}`,
        kind: step.kind,
        label: step.label,
        plan: { id: "plan-0001", step: index + 1, total: steps.length, held: false },
        state: index === 0 ? "queued" : "pending",
        stage: null,
        detail: null,
        progress: 0,
        compute_phase: null,
      }));
      currentJobs = [...created, ...currentJobs];
      await fulfillJson(route, { plan_id: "plan-0001", jobs: created }, 202);
      return;
    }
    const trackUpdateMatch = path.match(/^\/v1\/tracks\/(track-\d+)$/);
    if (method === "PATCH" && trackUpdateMatch) {
      const body = request.postDataJSON() as { instrument?: string; display_name?: string };
      currentTracks = currentTracks.map((track) =>
        track.id === trackUpdateMatch[1]
          ? {
              ...track,
              ...(body.instrument ? { instrument: body.instrument } : {}),
              ...(body.display_name ? { display_name: body.display_name } : {}),
            }
          : track,
      );
      await fulfillJson(route, currentTracks.find((track) => track.id === trackUpdateMatch[1]));
      return;
    }
    if (method === "GET" && path === "/v1/system/capabilities") {
      await fulfillJson(route, capabilities);
      return;
    }
    const scoreMatch = path.match(/^\/v1\/score-versions\/(version-\d+)\/events$/);
    if (method === "GET" && scoreMatch) {
      await fulfillJson(route, scoreEvents(scoreMatch[1]));
      return;
    }
    const readingMatch = path.match(/^\/v1\/score-versions\/version-\d+\/(timeline|musicxml)$/);
    if (method === "GET" && readingMatch) {
      if (readingMatch[1] === "timeline") await fulfillJson(route, { ...timeline, semitones: options.semitones ?? 0 });
      else await route.fulfill({ status: 200, contentType: "application/xml", body: options.tablature ? tablatureXml() : scoreXml() });
      return;
    }
    const jobActionMatch = path.match(/^\/v1\/jobs\/([^/]+)\/(cancel|resume)$/);
    if (method === "POST" && jobActionMatch) {
      const [, jobId, action] = jobActionMatch;
      currentJobs = currentJobs.map((job) => {
        if (job.job_id !== jobId) return job;
        if (action === "cancel") return { ...job, cancel_requested: true };
        return {
          ...job,
          state: "queued",
          cancel_requested: false,
          progress: 0,
          error: null,
          stage: "preprocess",
          stage_results: {},
        };
      });
      await fulfillJson(route, currentJobs.find((job) => job.job_id === jobId));
      return;
    }
    const jobDeleteMatch = path.match(/^\/v1\/jobs\/([^/]+)$/);
    if (method === "DELETE" && jobDeleteMatch) {
      currentJobs = currentJobs.filter((job) => job.job_id !== jobDeleteMatch[1]);
      await route.fulfill({ status: 204, body: "" });
      return;
    }
    if (method === "GET" && path === "/v1/jobs/job-active-0001/events") {
      await route.fulfill({ status: 200, contentType: "text/event-stream", body: ": fixture\n\n" });
      return;
    }
    await fulfillJson(route, { detail: `Fixture no definido: ${method} ${path}` }, 404);
  });
}
