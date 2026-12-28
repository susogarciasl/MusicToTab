import { expect, test, type Page, type TestInfo } from "@playwright/test";
import { installMusicToTabMocks, PROJECT_ID } from "./fixtures/music-to-tab";

async function openMidi(page: Page) {
  await installMusicToTabMocks(page);
  await page.goto(`/projects/${PROJECT_ID}?view=midi`);
  await page.locator(".midi-studio").waitFor({ state: "visible" });
  await expect(page.getByText("Loading the notes…")).toBeHidden();
}

test("adapta rack y chips manteniendo las visualizaciones automáticas", async ({ page }, testInfo) => {
  await openMidi(page);
  const viewport = testInfo.project.use.viewport as { width: number; height: number };
  const touchLayout = viewport.width <= 1024;
  const rack = page.locator(".midi-track-rack");
  const chips = page.locator(".midi-track-chips");

  if (touchLayout) {
    await expect(chips).toBeVisible();
    await expect(rack).toBeHidden();
    const firstChip = chips.locator(".midi-track-chip").first();
    const box = await firstChip.boundingBox();
    expect(box?.height ?? 0).toBeGreaterThanOrEqual(44);
  } else {
    await expect(rack).toBeVisible();
    await expect(chips).toBeHidden();
    const visualHeader = page.locator(".midi-visual-stage > header");
    const headerBox = await visualHeader.boundingBox();
    for (const name of ["Rename", "Delete", "Download MIDI", "Download score as PDF"]) {
      const action = visualHeader.getByRole("button", { name });
      await expect(action).toBeVisible();
      const actionBox = await action.boundingBox();
      expect((actionBox?.y ?? 0) + (actionBox?.height ?? 0)).toBeLessThanOrEqual(
        (headerBox?.y ?? 0) + (headerBox?.height ?? 0) + 1,
      );
    }
  }

  const viewSelects = rack.locator("select");
  await expect(viewSelects.nth(0)).toHaveValue("score");
  await expect(viewSelects.nth(1)).toHaveValue("piano_roll");
  await expect(viewSelects.nth(2)).toHaveValue("tablature");
  await expect(viewSelects.nth(3)).toHaveValue("drum_kit");
  await expect(viewSelects.nth(4)).toHaveValue("tablature");

  const dimensions = await page.evaluate(() => ({
    clientWidth: document.documentElement.clientWidth,
    scrollWidth: document.documentElement.scrollWidth,
  }));
  expect(dimensions.scrollWidth).toBeLessThanOrEqual(dimensions.clientWidth + 1);
});

test("separa inclusión y foco, conserva estado al rotar y ofrece modo interpretación", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "phone-reference", "Flujo funcional único");
  await openMidi(page);

  const chips = page.locator(".midi-track-chip");
  await expect(chips).toHaveCount(7);
  const voiceSelection = chips.nth(0).getByRole("button", { name: "Include Voice in playback" });
  await expect(voiceSelection).toHaveAttribute("aria-pressed", "true");
  await expect(chips.nth(0).getByRole("button", { name: "Mute Voice" })).toBeVisible();
  await expect(chips.nth(0).getByRole("button", { name: "Solo Voice" })).toBeVisible();
  await voiceSelection.click();
  await expect(voiceSelection).toHaveAttribute("aria-pressed", "false");
  await chips.nth(1).getByRole("button", { name: "Acoustic piano", exact: true }).click();
  await expect(chips.nth(1).getByRole("button", { name: "Acoustic piano", exact: true })).toHaveAttribute("aria-pressed", "true");
  await expect(page.locator(".studio-vertical-piano")).toBeVisible();
  await expect(page.getByText("Left", { exact: true })).toBeVisible();
  await expect(page.getByText("Right", { exact: true })).toBeVisible();

  const seek = page.getByRole("slider", { name: "MIDI position" });
  await seek.fill("1");
  await page.getByRole("button", { name: "Options" }).click();
  const sheet = page.getByRole("dialog", { name: "Acoustic piano options" });
  await expect(sheet).toBeVisible();
  const midiInstrument = sheet.getByRole("combobox", { name: "Acoustic piano MIDI instrument" });
  await expect(midiInstrument).toBeVisible();
  await expect(midiInstrument.locator("option")).toHaveCount(15);
  await expect(midiInstrument.locator("option").nth(1)).toHaveCSS("color", "rgb(232, 238, 247)");
  await expect(midiInstrument.locator("option").nth(1)).toHaveCSS("background-color", "rgb(17, 23, 32)");
  await expect(midiInstrument.locator("option")).toContainText([
    "Acoustic piano",
    "Electric piano",
    "Organ",
    "Acoustic guitar",
    "Electric guitar",
    "Distorted guitar",
    "Bass",
    "Violin",
    "String ensemble",
    "Trumpet",
    "Alto sax",
    "Oboe",
    "Clarinet",
    "Flute",
    "Drums",
  ]);
  await expect(sheet.getByRole("button", { name: "Download MIDI" })).toBeVisible();
  await expect(sheet.getByRole("button", { name: /Download score as PDF/ })).toBeVisible();

  const fullKeyboard = sheet.getByRole("checkbox", { name: "Show all 88 keys" });
  await expect(page.locator(".studio-piano-key.white")).not.toHaveCount(52);
  await fullKeyboard.check();
  await expect(page.locator(".studio-piano-key.white")).toHaveCount(52);

  const visual = sheet.getByRole("combobox", { name: "Acoustic piano visualization" });
  await visual.selectOption("tablature");
  await expect(page.locator(".studio-tablature")).toBeVisible();
  await visual.selectOption("piano_roll");
  await sheet.getByRole("button", { name: "Performance mode" }).click();
  await expect(page.locator(".midi-studio")).toHaveClass(/is-performance/);

  await page.setViewportSize({ width: 844, height: 390 });
  await expect(seek).toHaveValue("1");
  await expect(page.locator(".studio-vertical-piano")).toBeVisible();
  await page.getByRole("button", { name: "Options" }).click();
  await page.getByRole("button", { name: "Exit performance mode" }).click();
  await expect(page.locator(".midi-studio")).not.toHaveClass(/is-performance/);
});

test("permite cambiar el instrumento MIDI desde el reproductor", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "phone-reference", "Flujo funcional único");
  await openMidi(page);

  const pianoTrack = page.locator(".midi-track-chip").nth(1);
  await pianoTrack.getByRole("button", { name: "Acoustic piano", exact: true }).click();
  await page.getByRole("button", { name: "Options" }).click();
  const selector = page.getByRole("dialog", { name: "Acoustic piano options" })
    .getByRole("combobox", { name: "Acoustic piano MIDI instrument" });
  await expect(selector.locator("option")).toHaveCount(15);

  const updateRequest = page.waitForRequest((request) =>
    request.method() === "PATCH" && request.url().endsWith("/v1/tracks/track-2"),
  );
  await selector.selectOption("oboe");
  expect((await updateRequest).postDataJSON()).toEqual({ instrument: "oboe" });
  await expect(page.locator(".midi-track-chip").nth(1).getByRole("button", { name: "Oboe", exact: true })).toBeVisible();
});
