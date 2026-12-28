import { expect, test, type Page, type TestInfo } from "@playwright/test";
import { installMusicToTabMocks, PROJECT_ID } from "./fixtures/music-to-tab";

async function openProject(page: Page, view = "audio") {
  await installMusicToTabMocks(page);
  await page.goto(`/projects/${PROJECT_ID}?view=${view}`);
  await page.getByRole("heading", { name: /Proyecto responsive/ }).waitFor({ state: "visible" });
}

test("mantiene visible el progreso activo y un acceso usable a trabajos", async ({ page }, testInfo) => {
  await openProject(page);
  const viewport = testInfo.project.use.viewport as { width: number; height: number };
  const singleView = viewport.width < 600 || (viewport.width < 900 && viewport.height <= 500);
  const capsule = page.getByRole("button", { name: /Open jobs, 18%/ });

  if (singleView) {
    await expect(capsule).toBeVisible();
    await expect(capsule).toContainText("Preparing engines");
    await expect(capsule.locator("time")).not.toHaveText("—");
    const box = await capsule.boundingBox();
    expect(box?.height ?? 0).toBeGreaterThanOrEqual(44);
    await capsule.click();
  } else {
    await expect(capsule).toBeHidden();
    if (viewport.width < 1200) {
      await page.getByRole("button", { name: /Jobs/ }).first().click();
    }
  }

  if (viewport.width < 1200) await expect(page).toHaveURL(new RegExp("[?&]view=jobs"));
  await expect(page.getByRole("heading", { name: "In progress" })).toBeVisible();
  await expect(page.getByText("Previous", { exact: false })).toBeVisible();

  const dimensions = await page.evaluate(() => ({
    clientWidth: document.documentElement.clientWidth,
    scrollWidth: document.documentElement.scrollWidth,
  }));
  expect(dimensions.scrollWidth).toBeLessThanOrEqual(dimensions.clientWidth + 1);
});

test("cancela, reanuda y borra mediante controles propios de la aplicación", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "phone-reference", "Flujo funcional único");
  await openProject(page, "jobs");

  await page.getByRole("button", { name: "CANCEL" }).click();
  await expect(page.getByRole("button", { name: "CANCELLING…" })).toBeDisabled();

  const previous = page.locator(".jobs-previous");
  await previous.locator("summary").click();
  await previous.getByRole("button", { name: "RESUME" }).click();
  await expect(page.getByText("Synthetic failure used to validate", { exact: false })).toHaveCount(0);

  await previous.getByRole("button", { name: "DELETE" }).first().click();
  const dialog = page.getByRole("dialog", { name: "DELETE JOB" });
  await expect(dialog).toBeVisible();
  await dialog.getByRole("button", { name: "Delete job" }).click();
  await expect(dialog).toBeHidden();
});

test("reescribe las partituras con otro compás sin transcribir otra vez", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "phone-reference", "Flujo funcional único");
  await installMusicToTabMocks(page, { initialJobs: [] });
  await page.goto(`/projects/${PROJECT_ID}?view=prepare`);
  await page.getByRole("button", { name: "I want to change…" }).click();
  const dialog = page.getByRole("dialog", { name: "I want to change…" });
  await dialog.getByText("The time signature", { exact: true }).click();
  await dialog.getByRole("combobox", { name: "Time signature" }).selectOption("3/4");

  const request = page.waitForRequest((r) => r.url().endsWith("/requests") && r.method() === "POST");
  await dialog.getByRole("button", { name: /^Change it/ }).click();
  expect((await request).postDataJSON()).toEqual({ goal: "meter", meter: "3/4" });
  await expect(dialog).toBeHidden();
});
