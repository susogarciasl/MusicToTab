import { expect, test, type Page, type TestInfo } from "@playwright/test";
import {
  CREATED_PROJECT_ID,
  installMusicToTabMocks,
  project,
} from "./fixtures/music-to-tab";

async function openProjects(page: Page, options: { failUploadOnce?: boolean } = {}) {
  await installMusicToTabMocks(page, options);
  await page.goto("/projects");
  await page.getByRole("link", { name: `Open ${project.title}` }).waitFor({ state: "visible" });
}

async function expectNoDocumentOverflow(page: Page) {
  const dimensions = await page.evaluate(() => ({
    clientWidth: document.documentElement.clientWidth,
    scrollWidth: document.documentElement.scrollWidth,
  }));
  expect(dimensions.scrollWidth, JSON.stringify(dimensions)).toBeLessThanOrEqual(
    dimensions.clientWidth + 1,
  );
}

async function chooseFixtureAudio(page: Page) {
  await page.locator('.project-create-dialog input[type="file"]').setInputFiles({
    name: "Mi_ensayo-final.mp3",
    mimeType: "audio/mpeg",
    buffer: Buffer.from("audio sintético"),
  });
}

test("prioriza la biblioteca y adapta creación y acciones al viewport", async ({ page }, testInfo) => {
  await openProjects(page);
  await expect(page.getByRole("heading", { name: "Your projects" })).toBeVisible();
  await expect(page.locator(".projects-page form")).toHaveCount(0);

  const rowLink = page.getByRole("link", { name: `Open ${project.title}` });
  const rowBox = await rowLink.evaluate((element) => {
    const rect = element.getBoundingClientRect();
    return { width: rect.width, height: rect.height };
  });
  expect(rowBox.height).toBeGreaterThanOrEqual(64);
  expect(rowBox.width).toBeGreaterThan(250);

  const renameButton = page.getByRole("button", { name: `Rename ${project.title}` });
  const deleteButton = page.getByRole("button", { name: `Delete ${project.title}` });
  for (const actionButton of [renameButton, deleteButton]) {
    await expect(actionButton).toBeVisible();
    const actionBox = await actionButton.evaluate((element) => {
      const rect = element.getBoundingClientRect();
      return { width: rect.width, height: rect.height };
    });
    expect(actionBox.width).toBeGreaterThanOrEqual(44);
    expect(actionBox.height).toBeGreaterThanOrEqual(44);
  }

  await page.getByRole("button", { name: "New project" }).first().click();
  const creationDialog = page.getByRole("dialog", { name: "Create from audio" });
  await expect(creationDialog).toBeVisible();

  const viewport = testInfo.project.use.viewport as { width: number; height: number };
  const dialogBox = await creationDialog.evaluate((element) => {
    const rect = element.getBoundingClientRect();
    return { left: rect.left, right: rect.right, bottom: rect.bottom, width: rect.width };
  });
  if (viewport.width < 600) {
    expect(dialogBox.left).toBeLessThanOrEqual(1);
    expect(dialogBox.right).toBeGreaterThanOrEqual(viewport.width - 1);
    expect(dialogBox.bottom).toBeGreaterThanOrEqual(viewport.height - 1);
  } else {
    expect(dialogBox.left).toBeGreaterThan(0);
    expect(dialogBox.right).toBeLessThan(viewport.width);
  }
  await page.getByRole("button", { name: "Close project creation" }).click();

  await deleteButton.click();
  const deleteDialog = page.getByRole("dialog", { name: "DELETE PROJECT" });
  await expect(deleteDialog).toBeVisible();
  const deleteBox = await deleteDialog.evaluate((element) => {
    const rect = element.getBoundingClientRect();
    return { left: rect.left, right: rect.right, bottom: rect.bottom };
  });
  if (viewport.width < 600) {
    expect(deleteBox.left).toBeLessThanOrEqual(1);
    expect(deleteBox.right).toBeGreaterThanOrEqual(viewport.width - 1);
    expect(deleteBox.bottom).toBeGreaterThanOrEqual(viewport.height - 1);
  }
  await deleteDialog.getByRole("button", { name: "Cancel" }).click();
  await expectNoDocumentOverflow(page);
});

test("crea un proyecto en dos pasos y conserva sus datos al volver", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "phone-reference", "Flujo funcional único");
  await openProjects(page);
  await page.getByRole("button", { name: "New project" }).first().click();
  await chooseFixtureAudio(page);

  const title = page.getByRole("textbox", { name: "Project title" });
  await expect(title).toHaveValue("Mi ensayo final");
  await page.getByRole("button", { name: "Continue" }).click();
  await expect(page.getByRole("heading", { name: "Confirm processing" })).toBeVisible();
  await page.getByRole("button", { name: "Back" }).click();
  await expect(title).toHaveValue("Mi ensayo final");
  await expect(page.locator(".project-audio-dropzone")).toContainText("Mi_ensayo-final.mp3");

  await page.getByRole("button", { name: "Continue" }).click();
  await page.getByRole("checkbox", { name: /Required authorization/ }).check();
  await page.getByRole("checkbox", { name: /Optional anonymous metrics/ }).check();
  await page.getByRole("button", { name: "Create project" }).click();
  await expect(page.getByRole("status")).toContainText(/Uploading|Finalizing/);
  // Recién subida pregunta qué se quiere, y se puede dejar para luego.
  const wants = page.getByRole("dialog", { name: "Now I want…" });
  await expect(wants).toBeVisible();
  await expect(page).toHaveURL(new RegExp(`/projects/${CREATED_PROJECT_ID}\\?view=prepare$`));
  await wants.getByRole("button", { name: "Not now" }).click();
  await expect(wants).toBeHidden();
});

test("mantiene el error de subida al regresar al primer paso", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "phone-reference", "Flujo de error único");
  await openProjects(page, { failUploadOnce: true });
  await page.getByRole("button", { name: "New project" }).first().click();
  await chooseFixtureAudio(page);
  await page.getByRole("button", { name: "Continue" }).click();
  await page.getByRole("checkbox", { name: /Required authorization/ }).check();
  await page.getByRole("button", { name: "Create project" }).click();
  const creationDialog = page.getByRole("dialog", { name: "Create from audio" });
  await expect(creationDialog.getByRole("alert")).toContainText("The audio upload failed (500)");
  await page.getByRole("button", { name: "Back" }).click();
  await expect(creationDialog.getByRole("alert")).toContainText("The audio upload failed (500)");
  await expect(page.getByRole("textbox", { name: "Project title" })).toHaveValue("Mi ensayo final");
});
