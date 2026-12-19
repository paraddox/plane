// Run against the local synthetic workspace from seed_coordination_browser.py.
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || "playwright");
const fixture = JSON.parse(await readFile(process.env.COORDINATION_FIXTURE, "utf8"));
assert.equal(fixture.workspace, "coordination-dev");
const web = process.env.COORDINATION_WEB_URL || "http://127.0.0.1:3000";
assert.equal(new URL(web).hostname, "127.0.0.1");
const browser = await chromium.launch({ channel: "chrome", headless: true });
const context = await browser.newContext({ viewport: { width: 390, height: 844 } });
const path = `/workspaces/${fixture.workspace}/file-references/${randomUUID()}/`;
const file = { restricted: false, project: "Source project", name: "release.png", work_item: "SRC-42", image: true };
let details = { restricted: true, requested: false };
let requests = 0;
let previews = 0;
const errors = [];

try {
  await context.addCookies([
    { name: fixture.session_name, value: fixture.owner_session, url: web, httpOnly: true, sameSite: "Lax" },
  ]);
  await context.route("**/api" + path + "*", (route) => {
    if (new URL(route.request().url()).searchParams.has("download")) {
      previews++;
      assert.equal(details, file);
      return route.fulfill({
        contentType: "image/png",
        body: Buffer.from(
          "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
          "base64"
        ),
      });
    }
    if (route.request().method() === "POST") {
      requests++;
      details = { restricted: true, requested: true };
    }
    return route.fulfill({ json: details });
  });
  const page = await context.newPage();
  page.on("pageerror", (e) => errors.push(e.message));
  await page.goto(web + path.replace("/workspaces", ""));
  const request = page.getByRole("button", { name: "Request project access" });
  await request.waitFor();
  assert.doesNotMatch(await page.locator("main").last().innerText(), /release.png|Source project|SRC-42/);
  const download = page.getByRole("link", { name: "Download", exact: true });
  assert.equal(await download.count(), 0);
  await request.click();
  const pending = page.getByText("Project access requested", { exact: true });
  await pending.waitFor();
  await page.reload();
  await pending.waitFor();
  assert.equal(requests, 1);
  assert.equal(previews, 0);
  assert.equal(await request.count(), 0);
  details = file;
  await page.getByRole("button", { name: "Refresh", exact: true }).click();
  await download.waitFor();
  const source = page.getByRole("link", { name: "Source project / SRC-42" });
  assert.equal(await source.getAttribute("href"), `/${fixture.workspace}/browse/SRC-42/`);
  assert.equal(new URL(await download.getAttribute("href"), web).pathname, "/api" + path);
  await page.getByRole("img", { name: file.name }).waitFor();
  assert.ok(previews > 0);
  assert.ok(
    await page
      .locator("main")
      .last()
      .evaluate((element) => element.scrollWidth <= element.clientWidth)
  );
  await page.setViewportSize({ width: 1440, height: 940 });
  details = { restricted: true, requested: false };
  await page.reload();
  await request.waitFor();
  assert.equal(await download.count(), 0);
  assert.equal(await source.count(), 0);
  assert.deepEqual(errors, []);
  console.log("Attachment reference states passed");
} finally {
  await browser.close();
}
