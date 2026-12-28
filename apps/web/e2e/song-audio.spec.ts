import { expect, test, type Page } from "@playwright/test";
import { installMusicToTabMocks, PROJECT_ID, SCORE_TONE, TONES } from "./fixtures/music-to-tab";

// Escucha lo que sale de verdad por el altavoz: cada pista es un tono distinto.
test.skip(({ viewport }) => viewport?.width !== 1024, "Se prueba una vez, con el tamaño de un iPad");

type Heard = Window & { heard: () => number[]; contexts: AudioContext[]; stuck: boolean };

async function listen(page: Page) {
  await page.addInitScript(() => {
    const self = window as unknown as Heard;
    self.contexts = [];
    self.stuck = false;
    const probes: AnalyserNode[] = [];
    const connect = AudioNode.prototype.connect as (...args: unknown[]) => unknown;
    AudioNode.prototype.connect = function patched(this: AudioNode, ...args: unknown[]) {
      const target = args[0];
      if (target instanceof AudioDestinationNode) {
        let index = self.contexts.indexOf(target.context as AudioContext);
        if (index < 0) {
          index = self.contexts.push(target.context as AudioContext) - 1;
          const probe = target.context.createAnalyser();
          probe.fftSize = 8192;
          probe.smoothingTimeConstant = 0;
          probes.push(probe);
        }
        connect.call(this, probes[index]);
      }
      return connect.apply(this, args);
    } as typeof AudioNode.prototype.connect;
    // Como en Safari: la promesa puede no llegar nunca, y una salida puede quedarse muerta.
    const resume = AudioContext.prototype.resume;
    AudioContext.prototype.resume = function patched() {
      if (!self.stuck || !self.contexts.includes(this)) void resume.call(this);
      return new Promise(() => undefined);
    };
    self.heard = () => {
      const found = new Set<number>();
      probes.forEach((probe, index) => {
        if (self.contexts[index].state !== "running") return;
        const bins = new Float32Array(probe.frequencyBinCount);
        probe.getFloatFrequencyData(bins);
        for (let hz = 300; hz <= 1600; hz += 100) {
          const bin = Math.round((hz * probe.fftSize) / probe.context.sampleRate);
          if (Math.max(...bins.slice(bin - 1, bin + 2)) > -60) found.add(hz);
        }
      });
      return [...found].sort((left, right) => left - right);
    };
  });
}

const heard = (page: Page) => page.evaluate(() => (window as unknown as Heard).heard());
const tones = (...names: string[]) => names.map((name) => TONES[name]).sort((a, b) => a - b);
const STEMS = ["vocals", "piano", "bass", "drums", "guitar", "other"];

async function expectSilence(page: Page, during = 1_500) {
  await page.waitForTimeout(350);
  const until = Date.now() + during;
  while (Date.now() < until) {
    expect(await heard(page)).toEqual([]);
    await page.waitForTimeout(60);
  }
}

async function openMixer(page: Page, delay = 0) {
  await listen(page);
  await installMusicToTabMocks(page, { initialJobs: [], tones: { delay } });
  await page.goto(`/projects/${PROJECT_ID}?view=audio`);
  await page.locator(".audio-mixer").waitFor({ state: "visible" });
}

const include = (page: Page, name: string) =>
  page.getByRole("button", { name: `Include ${name} in playback` }).locator("visible=true");
const play = (page: Page) => page.getByRole("button", { name: "Play", exact: true });
const pause = (page: Page) => page.getByRole("button", { name: "Pause", exact: true });

test("el mezclador: se oye lo elegido, y al quitar o parar se calla", async ({ page }) => {
  await openMixer(page);
  await play(page).click();
  await expect.poll(() => heard(page)).toEqual(tones(...STEMS));

  await include(page, "Vocals").click();
  await expect.poll(() => heard(page)).toEqual(tones(...STEMS.slice(1)));
  await include(page, "Vocals").click();
  await expect.poll(() => heard(page)).toEqual(tones(...STEMS));

  await page.getByRole("slider", { name: "Audio position" }).fill("120");
  await expect(page.locator(".transport-time")).toHaveText(/^2:0[0-3]/);
  await page.waitForTimeout(700); // el salto calla un instante
  await expect.poll(() => heard(page)).toEqual(tones(...STEMS));
  // Pasa de un trozo al siguiente sin huecos.
  const until = Date.now() + 7_000;
  while (Date.now() < until) {
    expect(await heard(page)).toEqual(tones(...STEMS));
    await page.waitForTimeout(80);
  }

  await pause(page).click();
  await expectSilence(page);
  const place = await page.locator(".transport-time").textContent();
  await play(page).click();
  await expect.poll(() => heard(page)).toEqual(tones(...STEMS));
  expect(Number(place!.slice(2))).toBeGreaterThan(7);

  await page.getByRole("button", { name: "Stop and return to the beginning" }).click();
  await expectSilence(page);
});

test("el mezclador: el original y las pistas no suenan a la vez", async ({ page }) => {
  await openMixer(page);
  await play(page).click();
  await expect.poll(() => heard(page)).toEqual(tones(...STEMS));
  const original = page.locator(".mixer-select-toggle").locator("visible=true").first();
  await original.click();
  await expect.poll(() => heard(page)).toEqual(tones("original"));
  await original.click();
  await expect.poll(() => heard(page)).toEqual(tones(...STEMS));
});

test("parar mientras carga: no empieza a sonar después", async ({ page }) => {
  await openMixer(page, 900);
  await play(page).click();
  await page.waitForTimeout(500);
  await pause(page).click();
  await expectSilence(page, 3_000);

  // Muchos toques seguidos: manda el último.
  for (let index = 0; index < 5; index += 1) {
    await play(page).click();
    await page.waitForTimeout(120);
    await pause(page).click();
  }
  await expectSilence(page, 3_000);
  // Una pista quitada mientras se baja tampoco aparece luego.
  await play(page).click();
  await include(page, "Drums").click();
  await expect.poll(() => heard(page), { timeout: 15_000 }).toEqual(tones("vocals", "piano", "bass", "guitar", "other"));
});

test("el tono: sigue sonando hasta tener el nuevo, y la batería no cambia", async ({ page }) => {
  await openMixer(page, 700);
  await play(page).click();
  await expect.poll(() => heard(page), { timeout: 10_000 }).toEqual(tones(...STEMS));
  await page.getByRole("button", { name: "Settings" }).click();
  const pitch = page.getByRole("slider", { name: "Audio pitch shift in semitones" });
  const asked: number[] = [];
  page.on("request", (request) => {
    if (request.url().endsWith("/renditions")) asked.push(request.postDataJSON().semitones);
  });
  // Al arrastrar solo cuenta donde se suelta.
  for (const value of ["1", "2", "3"]) await pitch.fill(value);
  await page.waitForTimeout(900);
  expect(await heard(page)).toEqual(tones(...STEMS));
  const shifted = STEMS.map((name) => TONES[name] + (name === "drums" ? 0 : 100)).sort((a, b) => a - b);
  await expect.poll(() => heard(page), { timeout: 15_000 }).toEqual(shifted);
  expect(new Set(asked)).toEqual(new Set([3]));
  await expect(page.locator(".studio-inline-error")).toHaveCount(0);
  await expect(page.locator(".audio-key-status")).toHaveCount(0);

  await pause(page).click();
  await expectSilence(page);
  await pitch.fill("0");
  await expectSilence(page);
  await play(page).click();
  await expect.poll(() => heard(page), { timeout: 10_000 }).toEqual(tones(...STEMS));
  // Parar mientras se prepara otro tono: no arranca solo al terminar.
  await pitch.fill("-2");
  await page.waitForTimeout(800);
  await pause(page).click();
  await expectSilence(page, 4_000);
});

test("si el sistema corta el audio, se ve parado y vuelve a sonar", async ({ page }) => {
  await openMixer(page);
  await play(page).click();
  await expect.poll(() => heard(page)).toEqual(tones(...STEMS));
  await page.evaluate(() => (window as unknown as Heard).contexts.forEach((item) => void item.suspend()));
  await expect(play(page)).toBeVisible();
  await play(page).click();
  await expect.poll(() => heard(page)).toEqual(tones(...STEMS));

  // La salida de antes ya no responde: se abre otra.
  await page.evaluate(() => {
    const self = window as unknown as Heard;
    self.stuck = true;
    self.contexts.forEach((item) => void item.suspend());
  });
  await expect(play(page)).toBeVisible();
  await play(page).click();
  await expect.poll(() => heard(page), { timeout: 10_000 }).toEqual(tones(...STEMS));
});

test("tocar con la partitura: solo se oye lo elegido, y al salir no queda nada", async ({ page }) => {
  await openMixer(page);
  await play(page).click();
  await expect.poll(() => heard(page)).toEqual(tones(...STEMS));
  await page.getByRole("button", { name: /^Song|^Prepare/i }).locator("visible=true").first().click();
  await page.getByRole("button", { name: /^Play along with/ }).locator("visible=true").first().click();
  const reader = page.getByRole("dialog", { name: /^Play along with/ });
  await expect(reader.locator(".play-along-line svg").first()).toBeVisible({ timeout: 30_000 });
  // El mezclador se ha callado.
  await expectSilence(page, 600);

  const start = reader.getByRole("button", { name: "▶ Play" });
  const halt = reader.getByRole("button", { name: "❚❚ Pause" });
  await start.click();
  await expect.poll(() => heard(page), { timeout: 10_000 }).toEqual(tones(...STEMS));
  for (const name of ["Drums", "Guitar", "Other", "Bass", "Piano"]) {
    await reader.getByRole("button", { name, exact: true }).click();
  }
  await expect.poll(() => heard(page)).toEqual(tones("vocals"));
  await reader.getByRole("button", { name: "Next bar" }).click();
  await reader.getByRole("button", { name: "Next bar" }).click();
  await expect.poll(() => heard(page), { timeout: 10_000 }).toEqual(tones("vocals"));
  await halt.click();
  await expectSilence(page);
  await start.click();
  await expect.poll(() => heard(page), { timeout: 10_000 }).toEqual(tones("vocals"));
  await page.keyboard.press("Escape");
  await expect(reader).toBeHidden();
  await expectSilence(page);
});

test("en las vistas de teclado y batería se elige a qué se acompaña", async ({ page }) => {
  await listen(page);
  await installMusicToTabMocks(page, { initialJobs: [], tones: { delay: 0 } });
  await page.goto(`/projects/${PROJECT_ID}?view=midi`);
  await expect(page.getByText("Loading the notes…")).toBeHidden();
  await page.locator(".midi-track-chip").getByRole("button", { name: "Drums", exact: true }).click();
  await expect(page.locator(".studio-drum-kit")).toBeVisible();

  const choices = page.getByRole("group", { name: "What you hear" });
  const choose = (name: string) => choices.getByRole("button", { name, exact: true }).click();
  const synth = choices.getByRole("button", { name: "♪ Synth notes" });
  await expect(synth).toHaveAttribute("aria-pressed", "true");
  await choose("Vocals");
  await expect(synth).toHaveAttribute("aria-pressed", "false");
  await choose("Piano");
  await page.getByRole("button", { name: "Play MIDI" }).click();
  // Un compás de entrada, y la música.
  await expect(page.locator(".midi-count")).toBeVisible();
  await expect.poll(() => heard(page)).toEqual(tones("vocals", "piano"));
  await expect(page.locator(".midi-count")).toHaveCount(0);
  await choose("Vocals");
  await expect.poll(() => heard(page)).toEqual(tones("piano"));
  await page.locator(".midi-track-chip").getByRole("button", { name: "Acoustic piano", exact: true }).click();
  await expect(page.locator(".studio-vertical-piano")).toBeVisible();
  await expect.poll(() => heard(page)).toEqual(tones("piano"));

  // La posición es la de la grabación, también al saltar.
  await page.getByRole("slider", { name: "MIDI position" }).fill("90");
  await page.waitForTimeout(900);
  await expect.poll(() => heard(page)).toEqual(tones("piano"));
  await expect(page.locator(".midi-transport .transport-time")).toHaveText(/^1:3[01]/);
  await choose("Original");
  await expect.poll(() => heard(page)).toEqual(tones("original"));
  await page.getByRole("button", { name: "Pause MIDI" }).click();
  await expectSilence(page);

  // Lo que aún no ha entrado, avisa.
  await page.getByRole("button", { name: "Stop MIDI and return to the beginning" }).click();
  await choose("Drums");
  await expect(page.locator(".midi-backing")).toContainText("Drums starts at 0:20");
  await choose("Drums");
  await expect(synth).toHaveAttribute("aria-pressed", "true");
});

test("una partitura en otro tono: la grabación llega ya transportada, menos la batería", async ({ page }) => {
  await listen(page);
  await installMusicToTabMocks(page, { initialJobs: [], tones: { delay: 0 }, semitones: -2 });
  await page.goto(`/projects/${PROJECT_ID}?view=prepare`);
  await page.getByRole("button", { name: /^Play along with/ }).locator("visible=true").first().click();
  const reader = page.getByRole("dialog", { name: /^Play along with/ });
  await expect(reader.locator(".play-along-line svg").first()).toBeVisible({ timeout: 30_000 });
  await reader.getByRole("button", { name: "▶ Play" }).click();
  const expected = STEMS.map((name) => TONES[name] + (name === "drums" ? 0 : 100)).sort((a, b) => a - b);
  await expect.poll(() => heard(page), { timeout: 10_000 }).toEqual(expected);
  await reader.getByRole("button", { name: "❚❚ Pause" }).click();
  await expectSilence(page);
});

const clock = async (page: Page) => {
  const [minutes, seconds] = (await page.locator(".midi-transport .transport-time").textContent())!.split(":");
  return Number(minutes) * 60 + Number(seconds);
};

/** Segundos de canción que pasan por segundo de reloj. */
async function pace(read: () => Promise<number>, page: Page) {
  const from = await read();
  const started = Date.now();
  await page.waitForTimeout(6_000);
  return ((await read()) - from) / ((Date.now() - started) / 1000);
}

test("en las vistas de notas se toca más despacio, también con la grabación", async ({ page }) => {
  await listen(page);
  await installMusicToTabMocks(page, { initialJobs: [], tones: { delay: 0, entries: true } });
  await page.goto(`/projects/${PROJECT_ID}?view=midi`);
  await expect(page.getByText("Loading the notes…")).toBeHidden();
  const tempo = page.getByRole("combobox", { name: "Tempo" });
  // Compases de un segundo y cuatro negras.
  await expect(tempo.locator("option:checked")).toHaveText("100% · ♩ 240");
  await tempo.selectOption("20");
  await expect(page.getByRole("button", { name: "Slower" })).toBeDisabled();

  // Una grabación no baja tanto.
  const choices = page.getByRole("group", { name: "What you hear" });
  await choices.getByRole("button", { name: "Vocals", exact: true }).click();
  await expect(tempo).toHaveValue("40");
  await choices.getByRole("button", { name: "Drums", exact: true }).click();
  await tempo.selectOption("50");
  await page.getByRole("slider", { name: "MIDI position" }).fill("16");
  await page.getByRole("button", { name: "Play MIDI" }).click();
  await expect.poll(() => heard(page)).toEqual(tones("vocals"));
  const speed = await pace(() => clock(page), page);
  expect(speed).toBeGreaterThan(0.3);
  expect(speed).toBeLessThan(0.7);
  // La batería entra en el segundo 20 de la canción, que en el fichero lento es el 40.
  await expect.poll(() => heard(page), { timeout: 10_000, intervals: [50] }).toEqual(tones("vocals", "drums"));
  expect(await clock(page)).toBeGreaterThanOrEqual(19);
  expect(await clock(page)).toBeLessThanOrEqual(21);

  await page.getByRole("button", { name: "Faster" }).click();
  await expect(tempo).toHaveValue("55");
  await tempo.selectOption("100");
  await page.waitForTimeout(1_500);
  await expect.poll(() => heard(page)).toEqual(tones("vocals", "drums"));
  expect(await pace(() => clock(page), page)).toBeGreaterThan(0.8);
  await page.getByRole("button", { name: "Pause MIDI" }).click();
  await expectSilence(page);
});

test("tocar con la partitura más despacio: sigue sonando hasta tenerla, y se puede parar", async ({ page }) => {
  await listen(page);
  await installMusicToTabMocks(page, { initialJobs: [], tones: { delay: 500 } });
  await page.goto(`/projects/${PROJECT_ID}?view=prepare`);
  await page.getByRole("button", { name: /^Play along with/ }).locator("visible=true").first().click();
  const reader = page.getByRole("dialog", { name: /^Play along with/ });
  await expect(reader.locator(".play-along-line svg").first()).toBeVisible({ timeout: 30_000 });
  const asked: number[] = [];
  page.on("request", (request) => {
    if (request.url().endsWith("/renditions")) asked.push(request.postDataJSON().tempo_percent);
  });
  await reader.getByRole("button", { name: "▶ Play" }).click();
  await expect.poll(() => heard(page), { timeout: 10_000 }).toEqual(tones(...STEMS));
  const slower = reader.getByRole("button", { name: "Slower" });
  for (let index = 0; index < 10; index += 1) await slower.click();
  // Mientras se prepara no se calla.
  await page.waitForTimeout(700);
  expect(await heard(page)).toEqual(tones(...STEMS));
  await expect.poll(() => asked.length, { timeout: 10_000 }).toBe(STEMS.length);
  expect(new Set(asked)).toEqual(new Set([50]));
  await page.waitForTimeout(3_500);
  await expect.poll(() => heard(page)).toEqual(tones(...STEMS));
  const bar = async () => Number(await reader.getByRole("slider", { name: "Bar" }).inputValue());
  const speed = await pace(bar, page);
  expect(speed).toBeGreaterThan(0.3);
  expect(speed).toBeLessThan(0.7);

  // Parar mientras se prepara otra velocidad: no arranca solo, y al tocar va a la nueva.
  await reader.getByRole("combobox", { name: "Tempo" }).selectOption("75");
  await page.waitForTimeout(700);
  await reader.getByRole("button", { name: "❚❚ Pause" }).click();
  await expectSilence(page, 3_000);
  await reader.getByRole("button", { name: "▶ Play" }).click();
  await expect.poll(() => heard(page), { timeout: 10_000 }).toEqual(tones(...STEMS));
  await page.keyboard.press("Escape");
  await expectSilence(page);
  // Al volver a abrirla sigue a esa velocidad.
  await page.getByRole("button", { name: /^Play along with/ }).locator("visible=true").first().click();
  await expect(reader.getByRole("combobox", { name: "Tempo" })).toHaveValue("75");
});

test("tocar con la partitura oyendo solo la partitura", async ({ page }) => {
  await listen(page);
  await installMusicToTabMocks(page, { initialJobs: [], tones: { delay: 0 } });
  await page.goto(`/projects/${PROJECT_ID}?view=prepare`);
  await page.getByRole("button", { name: /^Play along with/ }).locator("visible=true").first().click();
  const reader = page.getByRole("dialog", { name: /^Play along with/ });
  await expect(reader.locator(".play-along-line svg").first()).toBeVisible({ timeout: 30_000 });
  const score = reader.getByRole("button", { name: "♪ Score" });
  const start = reader.getByRole("button", { name: "▶ Play" });
  const halt = reader.getByRole("button", { name: "❚❚ Pause" });
  const tempo = reader.getByRole("combobox", { name: "Tempo" });

  // De un toque: calla la grabación y quedan solo las notas.
  await score.click();
  await expect(reader.getByRole("button", { name: "Vocals", exact: true })).toHaveAttribute("aria-pressed", "false");
  await tempo.selectOption("20");
  await start.click();
  await expect(halt).toBeVisible({ timeout: 15_000 });
  await expect.poll(() => heard(page), { timeout: 15_000, intervals: [50] }).toEqual([SCORE_TONE]);
  await halt.click();
  await expectSilence(page);

  // Con la voz encima, que no puede ir tan lenta.
  await reader.getByRole("button", { name: "Vocals", exact: true }).click();
  await expect(tempo).toHaveValue("40");
  await expect(score).toHaveAttribute("aria-pressed", "true");
  await start.click();
  await expect
    .poll(() => heard(page), { timeout: 15_000, intervals: [50] })
    .toEqual([SCORE_TONE, TONES.vocals].sort((a, b) => a - b));
  // Al quitar la partitura sigue la voz, y al salir no queda nada.
  await score.click();
  await page.waitForTimeout(400);
  await expect.poll(() => heard(page)).toEqual(tones("vocals"));
  await score.click();
  await page.keyboard.press("Escape");
  await expectSilence(page, 3_000);
});
