/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 */

import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { createRequire } from "node:module";
import { join } from "node:path";

const { chromium } = createRequire(import.meta.url)(process.env.PLAYWRIGHT_MODULE || "playwright");
const origin = new URL(process.env.ADMIN_URL ?? "http://127.0.0.1:18130").origin;
assert.equal(new URL(origin).hostname, "127.0.0.1");
const browser = await chromium.launch({ channel: "chrome" });
const page = await browser.newPage({ serviceWorkers: "block", viewport: { width: 1360, height: 900 } });
const errors = [];
page.on("pageerror", (e) => errors.push(e.message));
const button = (name) => page.getByRole("button", { name, exact: true });
const screenshot = async (name) => {
  if (process.env.ADMIN_EMAIL_OUTPUT)
    await page.screenshot({ path: join(process.env.ADMIN_EMAIL_OUTPUT, name + ".png") });
};

const address = "plane@example.org";
const admin = { id: randomUUID(), email: "admin@example.org", display_name: "Admin", first_name: "Admin" };
const accounts = ["first", "second", "third"].map((name) => ({
  id: randomUUID(),
  name,
  email: name + "@example.org",
  submitted: false,
}));
const sends = [];
const previews = [];
const actions = [];
let allow = false;
let settings = { managed: true, active: null, pending: null };
const configs = {
  EMAIL_HOST: "",
  EMAIL_PORT: "587",
  EMAIL_FROM: "",
  EMAIL_HOST_USER: "",
  EMAIL_HOST_PASSWORD: "",
  EMAIL_USE_TLS: "1",
  EMAIL_USE_SSL: "0",
  ENABLE_SMTP: "0",
};

// Serve only local static files. No API call, including an unexpected send, can reach a real instance.
await page.route("**/*", (route) => {
  const request = route.request();
  const url = new URL(request.url());
  if (url.origin !== origin) return route.abort();
  if (request.method() === "GET" && url.pathname.startsWith("/god-mode/")) return route.continue();
  const data = request.postData() ? request.postDataJSON() : {};
  const respond = (json, status = 200) => route.fulfill({ json, status });
  switch (url.pathname) {
    case "/auth/get-csrf-token/":
      return respond({ csrf_token: "synthetic" });
    case "/api/instances/":
      return respond({
        instance: { is_setup_done: true, workspaces_exist: true, current_version: "1.3.1" },
        config: {},
      });
    case "/api/instances/admins/me/":
      return respond(admin);
    case "/api/instances/admins/":
      return respond([{ user: admin, role: 20 }]);
    case "/api/instances/configurations/":
      return respond(Object.entries(configs).map(([key, value]) => ({ key, value })));
    case "/api/instances/configurations/disable-email-feature/":
      settings = { managed: true, active: null, pending: null };
      return respond({});
    case "/api/instances/email/microsoft365/":
      if (request.method() === "GET") return respond(settings);
      actions.push(data);
      if (data.action === "generate") {
        settings.pending = {
          expires_at: data.expires_on + "T00:00:00Z",
          fingerprint: "ab".repeat(32),
          certificate: "PUBLIC CERTIFICATE",
        };
        return respond(settings);
      }
      if (data.action === "check") return respond({ message: "Credentials accepted." });
      if (data.action === "test") return respond({ message: "Test accepted." });
      if (data.action === "enable") {
        settings.active = { ...settings.pending, ...data };
        settings.pending = null;
        return respond(settings);
      }
      break;
    case "/api/instances/email/activations/":
      if (data.action === "preview") {
        previews.push(data);
        return respond({
          workspace: "Test",
          site: "https://plane.example.org",
          can_send: allow,
          skipped: 1,
          recipients: accounts,
        });
      }
      if (data.action === "send") {
        sends.push(data);
        return sends.length === 1 ? respond({ status: "accepted" }) : respond({ error: "Not accepted." }, 502);
      }
      break;
  }
  if (request.method() !== "GET") errors.push("Unexpected write: " + url.pathname);
  return respond({}, 404);
});

try {
  await page.goto(origin + "/god-mode/email/");
  await page.getByText("Delivery off").waitFor();
  assert.ok(await button("Enable Microsoft 365").isDisabled());
  await screenshot("disabled");
  await button("SMTP").click();
  await page.getByText("Host", { exact: true }).waitFor();
  await button("Microsoft 365").click();
  await page.getByLabel("Directory (tenant) ID").fill(randomUUID());
  await page.getByLabel("Application (client) ID").fill(randomUUID());
  await page.getByLabel("Sender email").fill(address);
  await page.getByLabel("Expiration date (UTC)").fill("2099-01-01");
  await button("Generate certificate").click();
  const link = page.getByRole("link", { name: "Download public certificate" });
  await link.waitFor();
  assert.ok(decodeURIComponent(await link.getAttribute("href")).endsWith(",PUBLIC CERTIFICATE"));
  await button("Test connection").click();
  await page.getByText("Credentials accepted.").waitFor();
  await button("Send test email").click();
  assert.ok(await button("Send").isDisabled());
  assert.deepEqual(
    actions.map((a) => a.action),
    ["generate", "check"]
  );
  await page.getByLabel("Test recipient").fill(admin.email);
  await button("Send").click();
  await page.getByText("Test accepted.").waitFor();
  assert.equal(actions.at(-1).receiver_email, admin.email);
  await button("Enable Microsoft 365").click();
  await page.getByText("Microsoft 365 · " + address).waitFor();
  await page.reload();
  await page.getByText("Microsoft 365 · " + address).waitFor();
  await screenshot("enabled");
  await page.setViewportSize({ width: 390, height: 844 });
  await button("Microsoft 365").click({ trial: true });
  await screenshot("mobile");
  assert.ok(await page.locator("main").evaluate((node) => node.scrollWidth === node.clientWidth));
  await page.setViewportSize({ width: 1360, height: 900 });
  await button("Account activations").click();
  const upload = () =>
    page.locator('input[type="file"]').setInputFiles({
      name: "activation-links.json",
      mimeType: "application/json",
      buffer: Buffer.from(
        JSON.stringify({ receipt: "receipt", accounts: [{ activation_url: "sensitive-never-upload" }] })
      ),
    });
  await upload();
  await page.getByText(/Preview only/).waitFor();
  assert.ok(await page.getByLabel(/Select all eligible/).isDisabled());
  assert.deepEqual(previews, [{ action: "preview", receipt: "receipt" }]);
  allow = true;
  await upload();
  await page.getByText(/Preview only/).waitFor({ state: "detached" });
  await page.getByLabel(/Select all eligible/).waitFor();
  assert.ok(await button("Review selected (0)").isDisabled());
  await page.getByLabel(/Select all eligible/).check();
  await button("Review selected (3)").click();
  await button("Back").click();
  assert.equal(sends.length, 0);
  await button("Review selected (3)").click();
  await button("Send activation emails (3)").click();
  await page.getByText(/Stopped at second/).waitFor();
  assert.deepEqual(
    sends.map((s) => s.confirm_email),
    accounts.slice(0, 2).map((u) => u.email)
  );
  assert.deepEqual(
    sends.map((s) => s.user_id),
    accounts.slice(0, 2).map((u) => u.id)
  );
  await page.getByText("Accepted by provider: 1").waitFor();
  assert.ok(await button("Review selected (2)").isEnabled());
  await screenshot("activations");
  await button("Delivery").click();
  await button("SMTP").click();
  await page.getByPlaceholder("email.google.com").fill("smtp.example.org");
  await page.getByPlaceholder("no-reply@projectplane.so").fill(address);
  assert.ok(await button("Save changes").isDisabled());
  await page.getByLabel(/Replace Microsoft 365/).check();
  await button("Save changes").click({ trial: true });
  await button("Microsoft 365").click();
  await button("Disable email").click();
  await button("Disable and remove").click();
  await page.getByText("Delivery off").waitFor();
  assert.deepEqual(
    actions.map((a) => a.action),
    ["generate", "check", "test", "enable"]
  );
  assert.deepEqual(errors, []);
  console.log("Admin email delivery and reviewed activations passed.");
} catch (error) {
  console.error(errors);
  await screenshot("failed");
  throw error;
} finally {
  await browser.close();
}
