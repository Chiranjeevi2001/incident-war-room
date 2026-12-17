// Run against a local replay configured with the scheduled uploader's receipt directory.
const assert = require("node:assert/strict");
const { mkdir } = require("node:fs/promises");
const { join } = require("node:path");
const { test } = require("node:test");
const { chromium } = require("playwright");

const origin = "http://127.0.0.1:" + (process.env.PAYLOOM_PORT || 8080);
const timeFormat = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});
const dayFormat = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Kolkata", year: "numeric", month: "short", day: "2-digit",
});

test("scheduled upload and chronological publish attempts match their receipts independently of replay", async t => {
  const browser = await chromium.launch({
    executablePath: process.env.PAYLOOM_CHROME || "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    args: ["--no-proxy-server"],
  });
  t.after(() => browser.close());
  const context = await browser.newContext({ viewport: { width: 1440, height: 1080 }, timezoneId: "Asia/Kolkata" });
  const page = await context.newPage();
  page.setDefaultTimeout(10000);
  const errors = [], mutations = [];
  page.on("pageerror", e => errors.push(e.message));
  await context.route("**/*", async route => {
    const req = route.request();
    if (new URL(req.url()).origin !== origin) return route.abort();
    if (!["GET", "HEAD", "OPTIONS"].includes(req.method())) {
      mutations.push(req.method()); return route.abort();
    }
    return route.continue();
  });

  async function receipt(endpoint) {
    const res = await page.request.get(origin + "/api/v1/proactive/" + endpoint, { maxRedirects: 0 });
    assert.equal(res.status(), 200);
    return res.json();
  }
  async function screenshot(name) {
    const dir = process.env.PAYLOOM_PROACTIVE_SCREENSHOTS;
    if (dir) { await mkdir(dir, { recursive: true }); await page.screenshot({ path: join(dir, name + ".png") }); }
  }
  const [today, history] = await Promise.all([receipt("daily-upload"), receipt("daily-upload/history")]);
  assert.ok(history.available && history.runs.length, "Configure the local replay with at least one actual upload receipt.");
  const runs = history.runs;
  const ids = runs.map(run => run.id);
  assert.equal(new Set(ids).size, ids.length);
  const times = runs.map(run => Date.parse(run.started_at));
  assert.deepEqual(times, [...times].sort((a,b) => b-a));

  await page.goto(origin + "/#/proactive");
  const daily = page.getByRole("region", { name: "Daily upload", exact: true });
  const historyView = page.getByRole("region", { name: "Upload history", exact: true });
  const replay = page.getByRole("region", { name: "Replay batch", exact: true });
  await replay.getByText("Last replay batch", { exact: true }).waitFor();
  await daily.getByText("09:00 IST", { exact: false }).first().waitFor();
  if (["failed", "succeeded"].includes(today.status)) {
    await daily.getByText(new RegExp("^" + today.status + "$", "i")).first().waitFor();
  }
  if (today.started_at) {
    await daily.getByText(timeFormat.format(new Date(today.started_at)), { exact: false }).first().waitFor();
  }
  if (today.finished_at) {
    await daily.getByText(timeFormat.format(new Date(today.finished_at)), { exact: false }).first().waitFor();
  }
  if (today.error) await daily.getByText(today.error, { exact: false }).first().waitFor();
  await screenshot("daily-upload-and-last-replay");

  await historyView.getByRole("button", { name: "Show upload history" }).click();
  const rows = historyView.locator("details");
  await rows.first().waitFor();
  assert.equal(await rows.count(), runs.length);
  for (const [i, run] of runs.entries()) {
    const summary = rows.nth(i).locator("summary");
    const text = await summary.innerText();
    const actualDate = dayFormat.format(new Date(run.started_at));
    const logDate = dayFormat.format(new Date(run.day + "T00:00:00+05:30"));
    assert.ok(text.includes(actualDate) && text.includes(timeFormat.format(new Date(run.started_at))),
      "Each upload has its own execution date and time");
    assert.ok(text.includes(run.scheduled ? "09:00 schedule" : (actualDate === logDate ? "Additional upload" : "Backfill")),
      "Scheduled, additional and backfill attempts match their receipt");
    if (["failed", "succeeded"].includes(run.status)) assert.match(text, new RegExp(run.status, "i"));
  }
  const toInspect = new Set([0]);
  const seenDates = new Map();
  for (const [i, run] of runs.entries()) {
    const date = dayFormat.format(new Date(run.started_at));
    if (seenDates.has(date)) { toInspect.add(seenDates.get(date)); toInspect.add(i); break; }
    seenDates.set(date, i);
  }
  const succeeded = runs.findIndex(r => r.status === "succeeded");
  if (succeeded >= 0) toInspect.add(succeeded);
  for (const i of toInspect) {
    const row = rows.nth(i), run = runs[i];
    await row.locator("summary").click();
    await row.getByText(/Log date/i).first().waitFor();
    await row.getByText(dayFormat.format(new Date(run.day + "T00:00:00+05:30")), { exact: true }).waitFor();
    if (run.status === "succeeded" && run.records !== null) {
      await row.getByText(new Intl.NumberFormat("en-GB").format(run.records), { exact: true }).waitFor();
    }
    if (run.error) await row.getByText(run.error, { exact: false }).first().waitFor();
    if (run.finished_at) {
      await row.getByText(timeFormat.format(new Date(run.finished_at)), { exact: false }).first().waitFor();
    }
    assert.equal(await row.getByRole("link", { name: "Open investigation" }).count(), 0);
    if (i === 0) await screenshot("upload-attempt-history");
    await row.locator("summary").click();
  }
  await historyView.getByRole("button", { name: "Hide upload history" }).click();
  await page.route("**/api/v1/proactive/overview", route => route.fulfill({
    json: { available: true, mode: "replay", runs: [], signals: [] },
  }));
  await page.reload();
  await daily.waitFor();
  if (today.error) await daily.getByText(today.error, { exact: false }).first().waitFor();
  assert.deepEqual(errors, []);
  assert.deepEqual(mutations, []);
  t.diagnostic(runs.length + " dated upload attempts checked; " + toInspect.size + " receipt details opened");
});
