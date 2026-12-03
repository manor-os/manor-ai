import { expect, test, type Page } from "@playwright/test";

async function openDelivery(page: Page, query = "") {
  await page.goto(`/e2e/fixtures/workspace-client-delivery.html?locale=en&crm=1${query}`);
  await page.getByRole("button", { name: "Deliver to a client", exact: true }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("button", { name: "Send delivery invitation" })).toBeEnabled();
  return dialog;
}

async function submitAndRead(page: Page) {
  await page.getByRole("button", { name: "Send delivery invitation" }).click();
  await expect(page.getByRole("heading", { name: "Invitation email sent" })).toBeVisible();
  await page.getByRole("button", { name: "Close", exact: true }).click();
  return JSON.parse(await page.getByTestId("delivery-trace").innerText());
}

test("customer can decline automatic maintenance when accepting the delivery", async ({ page }) => {
  await page.goto("/e2e/fixtures/client-delivery.html?locale=en&receive=1");
  const consent = page.getByRole("checkbox", { name: /Automatically receive updates from the source Workspace/ });
  await expect(consent).toBeChecked();
  await consent.uncheck();
  await page.getByRole("button", { name: "Accept as owner", exact: true }).click();
  await expect(page.getByRole("button", { name: "Open Workspace", exact: true })).toBeVisible();
  expect(await page.evaluate(() => (window as unknown as { deliveryAcceptanceRequests: boolean[] }).deliveryAcceptanceRequests)).toEqual([false]);
});

test("delivery copies exactly explicitly selected starter IDs and defaults to none", async ({ page }) => {
  const dialog = await openDelivery(page, "&initial_template=1&fault=prepare");
  await expect(dialog.getByRole("checkbox", { name: /^templates\// })).toHaveCount(3);
  await expect(dialog.getByRole("checkbox", { name: /^templates\//, checked: true })).toHaveCount(0);
  await expect(dialog.getByRole("checkbox", { name: "Offer automatic source updates to this customer" })).toBeChecked();
  await expect(dialog.getByText("Initial template · current working data excluded", { exact: true })).toBeVisible();
  await expect(dialog.getByText("Required by: Review support queue", { exact: true })).toBeVisible();
  await dialog.getByRole("checkbox", { name: "templates/template-2.csv", exact: true }).click();
  await dialog.getByRole("button", { name: "Send delivery invitation" }).click();
  await expect(dialog.getByRole("alert")).toContainText("测试生成失败");
  await dialog.getByRole("checkbox", { name: "templates/template-2.csv", exact: true }).click();
  await expect(dialog.getByRole("alert")).toHaveCount(0);
  await dialog.getByRole("checkbox", { name: "templates/template-2.csv", exact: true }).click();
  await page.screenshot({ path: test.info().outputPath("delivery-starters-desktop.png") });
  const result = await submitAndRead(page);
  expect(result.created).toBe(1);
  expect(result.trace[0].knowledge_document_ids).toEqual(["source-starter-2"]);
  expect(result.trace[0].auto_follow).toBe(true);
  await page.getByRole("button", { name: "Deliver to a client", exact: true }).click();
  await expect(page.getByRole("checkbox", { name: /^templates\//, checked: true })).toHaveCount(0);
  await page.getByRole("checkbox", { name: "Offer automatic source updates to this customer" }).uncheck();
  const second = await submitAndRead(page);
  expect(second.trace[2].knowledge_document_ids).toEqual([]);
  expect(second.trace[2].auto_follow).toBe(false);
});

test("selection survives pagination, caps at 64 and clears when the source changes", async ({ page }) => {
  const dialog = await openDelivery(page, "&many_starters=1");
  for (let i = 1; i <= 50; i++) await dialog.getByRole("checkbox", { name: `templates/template-${i}.csv`, exact: true }).click();
  await dialog.getByRole("button", { name: "Next files" }).click();
  for (let i = 51; i <= 64; i++) await dialog.getByRole("checkbox", { name: `templates/template-${i}.csv`, exact: true }).click();
  await expect(dialog.getByText("Selected files: 64 (maximum 64)", { exact: true })).toBeVisible();
  await expect(dialog.getByRole("checkbox", { name: "templates/template-65.csv", exact: true })).toBeDisabled();
  await dialog.getByRole("button", { name: "Previous files" }).click();
  await expect(dialog.getByRole("checkbox", { name: /^templates\//, checked: true })).toHaveCount(50);
  await dialog.getByRole("button", { name: "Choose a Workspace" }).click();
  await page.getByRole("option", { name: "Second Workspace", exact: true }).click();
  await expect(dialog.getByText("Selected files: 0 (maximum 64)", { exact: true })).toBeVisible();
  await expect(dialog.getByRole("checkbox", { name: /^templates\//, checked: true })).toHaveCount(0);
});

test("failed starter lookup can retry without selecting files or creating an invitation", async ({ page }) => {
  const dialog = await openDelivery(page, "&fault=knowledge");
  await expect(dialog.getByRole("alert")).toContainText("Could not load starter files.");
  await dialog.getByRole("button", { name: "Retry", exact: true }).click();
  await expect(dialog.getByRole("checkbox", { name: /^templates\// })).toHaveCount(3);
  await expect(dialog.getByRole("checkbox", { name: /^templates\//, checked: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Close", exact: true }).click();
  expect(JSON.parse(await page.getByTestId("delivery-trace").innerText()).created).toBe(0);
});

test("narrow layout supports keyboard selection and an empty candidate list", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const dialog = await openDelivery(page);
  const file = dialog.getByRole("checkbox", { name: "templates/template-1.csv", exact: true });
  await file.focus();
  await page.keyboard.press("Space");
  await expect(file).toBeChecked();
  const box = await dialog.boundingBox();
  expect(box!.width).toBeLessThanOrEqual(390);
  expect(box!.x).toBeGreaterThanOrEqual(0);
  await page.screenshot({ path: test.info().outputPath("delivery-starters-mobile.png") });
  await page.goto("/e2e/fixtures/workspace-client-delivery.html?locale=en&crm=1&no_starters=1");
  await page.getByRole("button", { name: "Deliver to a client", exact: true }).click();
  await expect(page.getByText("No eligible starter files.", { exact: true })).toBeVisible();
  expect((await submitAndRead(page)).trace[0].knowledge_document_ids).toEqual([]);
});


test("changing the signed-in company clears starter selection while the dialog stays open", async ({ page }) => {
  const dialog = await openDelivery(page);
  await dialog.getByRole("checkbox", { name: "templates/template-2.csv", exact: true }).click();
  await expect(dialog.getByRole("checkbox", { name: /^templates\//, checked: true })).toHaveCount(1);
  await page.evaluate(() => window.dispatchEvent(new Event("fixture-account-change")));
  await expect(dialog.getByRole("checkbox", { name: /^templates\//, checked: true })).toHaveCount(0);
  await expect(dialog.getByText("Selected files: 0 (maximum 64)", { exact: true })).toBeVisible();
  expect((await submitAndRead(page)).trace[0].knowledge_document_ids).toEqual([]);
});
