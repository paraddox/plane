import assert from "node:assert/strict";
import { mkdir, readFile } from "node:fs/promises";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || "playwright");
const fixture = JSON.parse(await readFile(process.env.COORDINATION_FIXTURE, "utf8"));
const web = process.env.COORDINATION_WEB_URL || "http://127.0.0.1:3000";
const backend = process.env.COORDINATION_API_URL || "http://127.0.0.1:8000";
for (const url of [web, backend]) assert.equal(new URL(url).hostname, "127.0.0.1");
assert.equal(fixture.workspace, "coordination-dev", "Use the disposable browser fixture");
const output = process.env.COORDINATION_BROWSER_OUTPUT;
await mkdir(output, { recursive: true });
const browser = await chromium.launch({ channel: "chrome", headless: true });
const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } });
await context.addCookies([
  { name: fixture.session_name, value: fixture.owner_session, url: web, httpOnly: true, sameSite: "Lax" },
]);
const page = await context.newPage();
const errors = [];
page.on("pageerror", (error) => errors.push(error.message));
const project = `/${fixture.workspace}/projects/${fixture.project}`;
const settings = `${web}/${fixture.workspace}/settings/projects/${fixture.project}/coordination/`;
const list = `${web}${project}/issues/`;
const issues = `${backend}/api/workspaces${project}/issues/`;
const selector = page.getByLabel("Execution mode", { exact: true });
const panel = page.getByRole("region", { name: "Agent workflow" });
const screenshot = (name) => page.screenshot({ path: `${output}/${name}.png`, fullPage: true });
const updated = (method, url) => page.waitForResponse((r) => r.request().method() === method && r.url() === url);

async function setDefault(mode) {
  await page.goto(settings);
  const enabled = page.getByLabel("Agent execution enabled");
  await enabled.check();
  await page.getByText(mode, { exact: true }).click();
  const save = page.getByRole("button", { name: "Save policy" });
  if (await save.isEnabled()) {
    await save.click();
    await page.getByRole("status").filter({ hasText: "Saved" }).waitFor();
  }
  assert.ok(await page.getByRole("radio", { name: mode, exact: true }).isChecked());
}

async function create(name, mode, expected) {
  await page.goto(list);
  await page.getByRole("button", { name: "Add work item", exact: true }).click();
  await page.getByPlaceholder("Title", { exact: true }).fill(name);
  if (mode !== "inherit") await selector.selectOption(mode);
  await screenshot("execution-mode-create");
  const [saved] = await Promise.all([
    updated("POST", issues),
    page.getByRole("button", { name: "Save", exact: true }).click(),
  ]);
  assert.equal(saved.status(), 201);
  const item = await saved.json();
  assert.equal(item.execution_mode, mode);
  assert.equal(item.effective_execution_mode, expected);
  return item;
}

async function expectMode(mode, agent) {
  await page.locator('select[aria-label="Execution mode"]:enabled').waitFor();
  assert.equal(await selector.inputValue(), mode);
  if (agent) await panel.waitFor();
  else {
    assert.equal(await panel.count(), 0);
    assert.equal(await page.getByRole("button", { name: "Agent conversation" }).count(), 0);
  }
}

async function switchMode(item, mode, expected) {
  const response = updated("PATCH", issues + item.id + "/");
  await selector.selectOption(mode);
  const saved = await response;
  assert.equal(saved.status(), 200);
  assert.equal((await saved.json()).effective_execution_mode, expected);
  await panel.waitFor({ state: expected === "agent" ? "visible" : "hidden" });
  await expectMode(mode, expected === "agent");
}

async function checkImportedTaskPin() {
  const url = issues + fixture.issue + "/";
  const original = await (await context.request.get(url)).json();
  await page.goto(list);
  await page.locator(`#issue-${fixture.issue}`).click({ button: "right" });
  await page
    .locator('.pointer-events-auto > [data-context-menu="true"]')
    .getByRole("button", { name: "Edit", exact: true })
    .last()
    .click();
  const edit = page.getByRole("dialog");
  await edit
    .locator(".ProseMirror")
    .getByText("Product requirements and acceptance criteria for agent delivery.")
    .waitFor();
  await edit.getByLabel("Execution mode", { exact: true }).selectOption("manual");
  const patch = updated("PATCH", url);
  await edit.getByRole("button", { name: "Update", exact: true }).click();
  const response = await patch;
  assert.equal(response.status(), 200);
  const saved = await response.json();
  assert.equal(saved.execution_mode, "manual");
  assert.equal(saved.spec_revision, original.spec_revision);
  const persisted = await (await context.request.get(url)).json();
  assert.equal(persisted.description_html, original.description_html);
  await page.goto(list + fixture.issue + "/");
  await expectMode("manual", false);
  await switchMode(original, "inherit", "manual");
}

async function checkMemberAccess(item) {
  const memberContext = await browser.newContext();
  try {
    await memberContext.addCookies([
      { name: fixture.session_name, value: fixture.reviewer_session, url: web, httpOnly: true, sameSite: "Lax" },
    ]);
    const member = await memberContext.newPage();
    member.on("pageerror", (error) => errors.push(error.message));
    await member.goto(list + item.id + "/");
    const mode = member.getByLabel("Execution mode", { exact: true });
    await member.getByLabel("Requirements", { exact: true }).and(member.locator("textarea:enabled")).waitFor();
    await mode.getByRole("option", { name: "Default: Manual" }).waitFor({ state: "attached" });
    assert.ok(await mode.isDisabled());
  } finally {
    await memberContext.close();
  }
}

try {
  await setDefault("Manual");
  await checkImportedTaskPin();
  const inherited = await create("Inherited work " + Date.now(), "inherit", "manual");
  await checkMemberAccess(inherited);
  const pinned = await create("Pinned work " + Date.now(), "manual", "manual");
  await page.goto(list);
  await page.getByText(inherited.name, { exact: true }).click();
  await expectMode("inherit", false);
  await screenshot("execution-mode-manual-peek");
  await switchMode(inherited, "agent", "agent");
  await page.goto(list + inherited.id + "/");
  await expectMode("agent", true);
  await switchMode(inherited, "inherit", "manual");
  await screenshot("execution-mode-manual-detail");
  await setDefault("Agent");
  await screenshot("execution-mode-project");
  await page.goto(list + inherited.id + "/");
  await expectMode("inherit", true);
  await page.goto(list + pinned.id + "/");
  await expectMode("manual", false);
  const exception = await create("Manual exception " + Date.now(), "manual", "manual");
  await page.goto(list + exception.id + "/");
  await expectMode("manual", false);
  const done = updated("PATCH", issues + exception.id + "/");
  await page.getByRole("button", { name: "Todo", exact: true }).first().click();
  await page.getByText("Done", { exact: true }).last().click();
  assert.equal((await done).status(), 200);
  await page.reload();
  await page.getByRole("button", { name: "Done", exact: true }).first().waitFor();
  assert.ok(await selector.isDisabled());
  await page.setViewportSize({ width: 390, height: 844 });
  await page.reload();
  // The full page also keeps a collapsible properties drawer off screen.
  const inlineMode = selector.first();
  await inlineMode.scrollIntoViewIfNeeded();
  await page.waitForFunction(() => {
    const select = document.querySelector('select[aria-label="Execution mode"]');
    const rect = select?.getBoundingClientRect();
    return (
      select?.value === "manual" &&
      rect.left >= 0 &&
      rect.right <= innerWidth &&
      rect.top >= 0 &&
      rect.bottom <= innerHeight
    );
  });
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await screenshot("execution-mode-mobile");
  await page.setViewportSize({ width: 1440, height: 1000 });
  await setDefault("Manual");
  await page.goto(list + inherited.id + "/");
  await expectMode("inherit", false);
  assert.deepEqual(errors, []);
  console.log("Passed: project defaults, creation, peek, full task, manual completion, reload and mobile layout");
} catch (error) {
  await screenshot("execution-mode-failure");
  throw error;
} finally {
  await browser.close();
}
