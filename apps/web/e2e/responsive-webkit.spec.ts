import { expect, test, type Page } from "@playwright/test";
import { installMusicToTabMocks, PROJECT_ID } from "./fixtures/music-to-tab";

async function expectNoDocumentOverflow(page: Page) {
  const dimensions = await page.evaluate(() => ({
    clientWidth: document.documentElement.clientWidth,
    scrollWidth: document.documentElement.scrollWidth,
  }));
  expect(dimensions.scrollWidth).toBeLessThanOrEqual(dimensions.clientWidth + 1);
}

test("WebKit conserva controles de audio y rangos táctiles", async ({ page }) => {
  await installMusicToTabMocks(page);
  await page.goto(`/projects/${PROJECT_ID}?view=audio`);
  await page.locator(".audio-mixer").waitFor({ state: "visible" });
  await expect(page.getByRole("slider", { name: "Audio position" })).toBeVisible();
  const settings = page.getByRole("button", { name: "Settings" });
  if (await settings.isVisible()) await settings.click();
  const pitch = page.getByRole("slider", { name: "Audio pitch shift in semitones" });
  await pitch.fill("-2");
  await expect(pitch).toHaveValue("-2");
  await expectNoDocumentOverflow(page);
});

test("WebKit conserva escenario MIDI, teclado y exportaciones", async ({ page }) => {
  await installMusicToTabMocks(page);
  await page.goto(`/projects/${PROJECT_ID}?view=midi`);
  await page.locator(".midi-studio").waitFor({ state: "visible" });
  await expect(page.getByText("Loading the notes…")).toBeHidden();
  const chips = page.locator(".midi-track-chip");
  if (await chips.first().isVisible()) {
    await chips.nth(1).getByRole("button", { name: "Acoustic piano", exact: true }).click();
    await page.getByRole("button", { name: "Options" }).click();
    await expect(page.getByRole("button", { name: "Download MIDI" })).toBeVisible();
  } else {
    await page.locator(".midi-rack-track").nth(1).click();
  }
  await expect(page.locator(".studio-live-keyboard")).toBeVisible();
  await expectNoDocumentOverflow(page);
});
