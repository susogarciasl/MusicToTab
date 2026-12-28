import { expect, test, type Page, type TestInfo } from "@playwright/test";
import { assets, installMusicToTabMocks, PROJECT_ID } from "./fixtures/music-to-tab";

async function openAudio(page: Page) {
  await installMusicToTabMocks(page);
  await page.goto(`/projects/${PROJECT_ID}?view=audio`);
  await page.locator(".audio-mixer").waitFor({ state: "visible" });
}

/** Acepta lo que el atajo ha dejado relleno en el panel y devuelve lo que se pide. */
async function sendRequest(page: Page) {
  const wants = page.getByRole("dialog", { name: "Now I want…" });
  await expect(wants).toBeVisible();
  const sent = page.waitForRequest(
    (request) => request.method() === "POST" && request.url().endsWith("/requests"),
  );
  await wants.getByRole("button", { name: /^Create it/ }).click();
  const body = (await sent).postDataJSON();
  await expect(wants).toBeHidden();
  return body;
}

test("presenta filas densas o tarjetas sin desbordar según el espacio", async ({ page }, testInfo) => {
  await openAudio(page);
  const viewport = testInfo.project.use.viewport as { width: number; height: number };
  const touchLayout = viewport.width <= 1024;
  const mobileCard = page.locator(".mixer-track-mobile").first();
  const desktopRow = page.locator(".mixer-track-desktop").first();

  if (touchLayout) {
    await expect(mobileCard).toBeVisible();
    await expect(desktopRow).toBeHidden();
    const cardBox = await mobileCard.boundingBox();
    expect(cardBox?.width ?? 0).toBeLessThanOrEqual(viewport.width);
    for (const control of await mobileCard.locator("button, input").all()) {
      const box = await control.boundingBox();
      if (box) expect(Math.max(box.width, box.height)).toBeGreaterThanOrEqual(44);
    }
  } else {
    await expect(desktopRow).toBeVisible();
    await expect(mobileCard).toBeHidden();
    await expect(
      page.locator(".mixer-track-desktop").filter({ hasText: "STEM" }).locator(".mixer-transcribe"),
    ).toHaveCount(6);
    await expect(page.getByRole("button", { name: "SPLIT GUITARS" })).toHaveCount(1);
    await expect(
      page
        .locator(".mixer-track-desktop")
        .filter({ hasText: "Piano" })
        .getByRole("switch", { name: "Use specialized piano model" }),
    ).toBeVisible();
  }

  const selectButton = (touchLayout ? mobileCard : desktopRow).locator(".mixer-select-toggle");
  const indicator = selectButton.locator("i");
  const buttonBox = await selectButton.boundingBox();
  const indicatorBox = await indicator.boundingBox();
  const horizontalOffset = Math.abs(
    (buttonBox?.x ?? 0) + (buttonBox?.width ?? 0) / 2
      - ((indicatorBox?.x ?? 0) + (indicatorBox?.width ?? 0) / 2),
  );
  const verticalOffset = Math.abs(
    (buttonBox?.y ?? 0) + (buttonBox?.height ?? 0) / 2
      - ((indicatorBox?.y ?? 0) + (indicatorBox?.height ?? 0) / 2),
  );
  expect(horizontalOffset).toBeLessThanOrEqual(1);
  expect(verticalOffset).toBeLessThanOrEqual(1);

  const dimensions = await page.evaluate(() => ({
    clientWidth: document.documentElement.clientWidth,
    scrollWidth: document.documentElement.scrollWidth,
  }));
  expect(dimensions.scrollWidth).toBeLessThanOrEqual(dimensions.clientWidth + 1);
});

test("opera mezcla, seek, tono, analizador y acciones de pista con tacto", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "phone-reference", "Flujo funcional único");
  await openAudio(page);

  const cards = page.locator(".mixer-track-mobile");
  await expect(cards).toHaveCount(7);
  const mix = cards.nth(0).locator(".mixer-select-toggle");
  const voice = cards.nth(1).getByRole("button", { name: "Include Vocals in playback" });
  await expect(mix).toHaveAttribute("aria-pressed", "false");
  await expect(voice).toHaveAttribute("aria-pressed", "true");
  await mix.click();
  await expect(mix).toHaveAttribute("aria-pressed", "true");

  await page.getByRole("button", { name: "Settings" }).click();
  const pitch = page.getByRole("slider", { name: "Audio pitch shift in semitones" });
  await pitch.fill("3");
  await expect(page.locator(".audio-pitch-control output")).toHaveText("+3");
  await page.getByRole("button", { name: "Reset pitch" }).click();
  await expect(pitch).toHaveValue("0");
  await expect(page.getByRole("button", { name: "Download mix MP3" })).toBeVisible();

  await page.getByRole("button", { name: "Play", exact: true }).click();
  await expect(page.locator(".audio-mixer .studio-inline-error")).toHaveCount(0);

  const spectrum = page.locator(".spectrum-panel");
  const compactHeight = (await spectrum.boundingBox())?.height ?? 0;
  await page.getByRole("button", { name: "Expand analyzer" }).click();
  await expect(page.getByRole("button", { name: "Collapse analyzer" })).toBeVisible();
  const expandedHeight = (await spectrum.boundingBox())?.height ?? 0;
  expect(expandedHeight).toBeGreaterThan(compactHeight);

  const muteVoice = cards.nth(1).getByRole("button", { name: "Mute Vocals" });
  const soloVoice = cards.nth(1).getByRole("button", { name: "Solo Vocals" });
  await expect(muteVoice).toBeVisible();
  await expect(soloVoice).toBeVisible();
  await muteVoice.click();
  await expect(muteVoice).toHaveAttribute("aria-pressed", "true");

  await cards.nth(1).getByRole("button", { name: /Vocals options/ }).click();
  const sheet = page.getByRole("dialog", { name: "Vocals options" });
  await expect(sheet).toBeVisible();
  // Con un trabajo en marcha también se puede pedir: se pone a la cola.
  await expect(sheet.getByRole("button", { name: "Get the notes of this track" })).toBeEnabled();
  await expect(sheet.getByRole("button", { name: "Download MP3" })).toBeVisible();
  await sheet.getByRole("button", { name: "Close options" }).click();
  await expect(sheet).toBeHidden();

  await expect(cards.nth(1).getByRole("slider", { name: "Vocals position" })).toBeVisible();

  for (let index = 2; index < 7; index += 1) {
    await cards.nth(index).getByRole("button", { name: /options/i }).click();
    const trackSheet = page.locator(".mobile-track-sheet");
    await expect(trackSheet.getByRole("button", { name: "Get the notes of this track" })).toBeVisible();
    await trackSheet.getByRole("button", { name: "Close options" }).click();
  }
});

test("transcribes a regular stem with the default MuScriptor model", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "phone-reference", "Flujo funcional único");
  await installMusicToTabMocks(page, { initialJobs: [] });
  await page.goto(`/projects/${PROJECT_ID}?view=audio`);
  await page.locator(".audio-mixer").waitFor({ state: "visible" });

  const guitar = page.locator(".mixer-track-mobile").nth(5);
  await guitar.getByRole("button", { name: /Guitar options/ }).click();
  await page
    .getByRole("dialog", { name: "Guitar options" })
    .getByRole("button", { name: "Get the notes of this track" })
    .click();
  expect(await sendRequest(page)).toMatchObject({
    goal: "notes",
    source: "guitar",
    backend: "muscriptor",
  });
});

test("lets a Piano stem opt into the specialized model", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "phone-reference", "Single functional flow");
  await installMusicToTabMocks(page, { initialJobs: [] });
  await page.goto(`/projects/${PROJECT_ID}?view=audio`);
  await page.locator(".audio-mixer").waitFor({ state: "visible" });

  const piano = page.locator(".mixer-track-mobile").nth(2);
  await piano.getByRole("button", { name: /Piano options/ }).click();
  const sheet = page.getByRole("dialog", { name: "Piano options" });
  const modelSwitch = sheet.getByRole("switch", { name: "Use specialized piano model" });
  await expect(modelSwitch).not.toBeChecked();
  await modelSwitch.check();
  await expect(modelSwitch).toBeChecked();

  await sheet.getByRole("button", { name: "Get the notes of this track" }).click();
  expect(await sendRequest(page)).toMatchObject({
    goal: "notes",
    source: "piano",
    backend: "high_resolution_piano",
  });
});

test("separa el stem Guitar en Lead y Rhythm desde su atajo", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "phone-reference", "Flujo funcional único");
  await installMusicToTabMocks(page, { initialJobs: [] });
  await page.goto(`/projects/${PROJECT_ID}?view=audio`);
  await page.locator(".audio-mixer").waitFor({ state: "visible" });

  const guitar = page.locator(".mixer-track-mobile").nth(5);
  await guitar.getByRole("button", { name: /Guitar options/ }).click();
  await page
    .getByRole("dialog", { name: "Guitar options" })
    .getByRole("button", { name: "Split into lead and rhythm guitars" })
    .click();
  expect(await sendRequest(page)).toEqual({ goal: "stems", split_guitars: true, redo: false });
});

test("Lead y Rhythm sustituyen a la pista Guitar original tras el split", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "phone-reference", "Flujo funcional único");
  await installMusicToTabMocks(page, { initialJobs: [] });
  const derivedGuitars = ["lead_guitar", "rhythm_guitar"].map((stem, index) => ({
    id: `asset-guitar-derived-${index + 1}`,
    kind: "stem",
    status: "ready",
    original_filename: `${stem}.wav`,
    stem_name: stem,
    duration_seconds: 248.4,
    parent_asset_id: "asset-stem-5",
    download_url: "http://127.0.0.1:3100/fixtures/silence.wav",
    meta: { model: "mel_band_roformer_lead_rhythm_guitar_listra92" },
  }));
  await page.route(`**/mock-api/v1/projects/${PROJECT_ID}/assets`, async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify([...assets, ...derivedGuitars]),
    });
  });

  await page.goto(`/projects/${PROJECT_ID}?view=audio`);
  await page.locator(".audio-mixer").waitFor({ state: "visible" });

  const mixer = page.locator(".audio-mixer");
  await expect(mixer.getByText("Guitar", { exact: true })).toHaveCount(0);
  await expect(mixer.getByText("Lead guitar", { exact: true })).toHaveCount(2);
  await expect(mixer.getByText("Rhythm guitar", { exact: true })).toHaveCount(2);
});

test("el original y las pistas separadas no suenan a la vez", async ({ page }, testInfo) => {
  test.skip(!["phone-reference", "desktop"].includes(testInfo.project.name), "Flujo funcional");
  await openAudio(page);
  const rows = page.locator(
    testInfo.project.name === "desktop" ? ".mixer-track-desktop" : ".mixer-track-mobile",
  );
  const include = (index: number) => rows.nth(index).locator(".mixer-select-toggle");
  const pressed = () =>
    rows.locator(".mixer-select-toggle").evaluateAll((buttons) =>
      buttons.map((button) => button.getAttribute("aria-pressed") === "true"),
    );
  const before = await pressed();
  expect(before[0]).toBe(false);
  expect(before.slice(1)).toContain(true);

  await include(0).click();
  expect(await pressed()).toEqual(before.map((_, index) => index === 0));
  await include(0).click();
  expect(await pressed()).toEqual(before);

  // Solo sobre el original lo activa; volver a una pista lo quita.
  await rows.nth(0).locator(".solo").click();
  expect(await pressed()).toEqual(before.map((_, index) => index === 0));
  await include(1).click();
  expect(await pressed()).toEqual(before.map((_, index) => index === 1));
});

test("el dibujo de cada pista es el de su sonido", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "phone-reference", "Flujo funcional único");
  await openAudio(page);
  const bars = (label: string) =>
    page
      .locator(".mixer-track-mobile")
      .filter({ hasText: label })
      .locator(".mini-waveform i")
      .evaluateAll((items) => items.map((item) => parseFloat((item as HTMLElement).style.height)));
  await expect.poll(async () => Math.max(...(await bars("Drums")))).toBeGreaterThan(50);
  const drums = await bars("Drums");
  // Calla los primeros 20 segundos de 248.
  expect(drums.slice(0, 8).every((height) => height < 5)).toBe(true);
  expect(drums.slice(9).every((height) => height > 50)).toBe(true);
  expect((await bars("Vocals"))[0]).toBeGreaterThan(50);
});
