import { expect, test } from "@playwright/test";
import { readFile } from "node:fs/promises";

test("misnamed HEIC uploads remain previewable and retry sends both real PNG files", async ({ page }) => {
  await page.goto("/e2e/fixtures/chat-upload-retry.html");
  await page.getByRole("button", { name: /IMG_9358.png/ }).click();
  const preview = page.locator(".chat-output-panel img").last();
  await expect(preview).toBeVisible();
  await expect.poll(() => preview.evaluate((image: HTMLImageElement) => image.naturalWidth)).toBe(96);
  await expect(page.getByText("2 个参考", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "重试", exact: true }).click();
  await expect(page.getByTestId("upload-receipt")).toContainText("收到 2 个文件");
  await expect(page.getByTestId("upload-receipt")).toContainText("IMG_9358.png: image/png, PNG=true");
  await expect(page.getByTestId("upload-receipt")).toContainText("IMG_9359.png: image/png, PNG=true");
});

test("downloaded local image retains PNG bytes and its filename", async ({ page }) => {
  await page.goto("/e2e/fixtures/chat-upload-retry.html?download");
  const downloadEvent = page.waitForEvent("download");
  await page.getByRole("button", { name: "下载 IMG_9358.png", exact: true }).click();
  const download = await downloadEvent;
  expect(download.suggestedFilename()).toBe("IMG_9358.png");
  const bytes = await readFile((await download.path())!);
  expect([...bytes.subarray(0, 8)]).toEqual([137, 80, 78, 71, 13, 10, 26, 10]);
});

test("decode failure leaves the draft and attachment available for retry", async ({ page }) => {
  await page.goto("/e2e/fixtures/chat-upload-retry.html?composer");
  await page.getByRole("button", { name: "发送", exact: true }).click();
  await expect(page.getByRole("alert")).toHaveText("无法处理图片，请重试或重新选择文件。");
  await expect(page.getByRole("textbox")).toContainText("转换这张图片");
  await expect(page.getByText("broken.heic", { exact: true })).toBeVisible();
  await expect(page.getByTestId("upload-receipt")).toHaveText("等待点击重试");
  await page.getByRole("button", { name: "发送", exact: true }).click();
  await expect(page.getByRole("alert")).toBeVisible();
  await page.getByRole("button", { name: "Remove broken.heic", exact: true }).click();
  await page.getByRole("button", { name: "换成有效图片", exact: true }).click();
  await expect(page.getByText("valid.heic", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "发送", exact: true }).click();
  await expect(page.getByTestId("upload-receipt")).toContainText("valid.png: image/png, PNG=true");
  await expect(page.getByRole("alert")).toHaveCount(0);
  await expect(page.getByRole("textbox")).toHaveText("");
});

test("files over the server's message limit are refused in the composer before any upload", async ({ page }) => {
  await page.goto("/e2e/fixtures/chat-upload-retry.html?composer");
  await page.getByRole("button", { name: "Remove broken.heic", exact: true }).click();
  await page.locator('input[type="file"]').setInputFiles([
    { name: "clip.mp4", mimeType: "video/mp4", buffer: Buffer.alloc(2 * 1024 * 1024) },
    { name: "notes.txt", mimeType: "text/plain", buffer: Buffer.from("small enough") },
  ]);
  await expect(page.getByRole("alert")).toHaveText(
    "附件超过单条消息 1 MB 的上限。更大的文件请先上传到知识库，再在聊天中引用。",
  );
  await expect(page.getByText("notes.txt", { exact: true })).toBeVisible();
  await expect(page.getByText("clip.mp4", { exact: true })).toHaveCount(0);
  await expect(page.getByTestId("upload-receipt")).toHaveText("等待点击重试");
  await page.getByRole("button", { name: "发送", exact: true }).click();
  await expect(page.getByTestId("upload-receipt")).toContainText("收到 1 个文件；notes.txt");
});
