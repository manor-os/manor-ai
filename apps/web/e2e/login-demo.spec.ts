import { expect, test } from "@playwright/test";
import { randomBytes, randomUUID } from "node:crypto";

test("a newly registered self-hosted user can sign in through the form", async ({ page, request }) => {
  const email = `oss-login-${randomUUID()}@example.test`;
  const password = randomBytes(24).toString("base64url");
  const registration = await request.post("/api/v1/auth/register", {
    data: { email, password, entity_name: "OSS login test" },
  });
  await expect(registration).toBeOK();

  await page.goto("/login");

  await page.locator('input[type="email"]').fill(email);
  await page.locator('input[type="password"]').fill(password);
  await page.locator('button[type="submit"]').click();

  await expect(page).not.toHaveURL(/\/login(?:[/?#]|$)/);
  await expect(page.locator('input[type="password"]')).toHaveCount(0);
});
