// Requires the local four-snapshot October seed replay with overlap enabled.
const assert = require("node:assert/strict");
const { mkdir } = require("node:fs/promises");
const { resolve } = require("node:path");
const { test } = require("node:test");
const { chromium } = require("playwright");

const origin = "http://127.0.0.1:" + (process.env.PAYLOOM_PORT || 8080);
const url = origin + "/#/proactive";

test("ingestion overview preserves each trigger's receipt, investigation and disposition", async (t) => {
  const browser = await chromium.launch({
    executablePath: process.env.PAYLOOM_CHROME || "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    args: ["--no-proxy-server"],
  });
  t.after(() => browser.close());
  const context = await browser.newContext({ viewport: { width: 1360, height: 1040 }, timezoneId: "Asia/Kolkata" });
  const page = await context.newPage();
  page.setDefaultTimeout(12000);
  const errors = [], mutations = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await context.route("**/*", async route => {
    const request = route.request();
    if (new URL(request.url()).origin !== origin) return route.abort();
    if (!["GET", "HEAD", "OPTIONS"].includes(request.method())) {
      mutations.push(request.method() + " " + new URL(request.url()).pathname);
      return route.abort();
    }
    await route.continue();
  });

  async function screenshot(name) {
    const dir = process.env.PAYLOOM_PROACTIVE_SCREENSHOTS;
    if (dir) {
      await mkdir(dir, { recursive: true });
      await page.screenshot({ path: resolve(dir, name + ".png") });
    }
  }

  // Use the original inbox API as an independent source for linked case and graph IDs.
  const inbox = await page.request.get(origin + "/api/v1/proactive?limit=1");
  assert.equal(inbox.status(), 200);
  const { cases, mode } = await inbox.json();
  assert.equal(mode, "replay");
  const availability = cases.find(c => c.family === "checkout_availability");
  const latency = cases.find(c => c.family === "checkout_latency");
  const overlap = availability?.reuse.observations.find(item => item.reason === "same_signal");
  assert.ok(availability?.investigation_id && latency?.investigation_id && overlap);
  assert.notEqual(availability.investigation_id, latency.investigation_id);
  const selectJob = page.getByRole("combobox", { name: "Inspect a replay batch" });
  const job = page.getByRole("region", { name: "Replay batch", exact: true });
  const availabilityGraph = page.getByRole("region", { name: "Availability", exact: true });
  const latencyGraph = page.getByRole("region", { name: "Latency", exact: true });
  const detail = page.getByRole("region", { name: "Trigger details", exact: true });

  async function assertTrigger(region, metric, disposition, expected, line) {
    await region.getByRole("button", { name: metric }).click();
    await detail.getByText(disposition, { exact: true }).waitFor();
    const contents = await detail.innerText();
    assert.ok(contents.includes(expected.investigation_id), contents);
    assert.match(contents, new RegExp(String(line)));
    const open = detail.getByRole("link", { name: "Open investigation", exact: true });
    const href = new URL(await open.getAttribute("href"), page.url());
    assert.equal(href.origin, origin);
    assert.equal(href.pathname, "/v1.html");
    assert.equal(href.searchParams.get("case"), expected.id);
    assert.equal(href.searchParams.get("investigation"), expected.investigation_id);
    return open;
  }

  await page.goto(url);
  await selectJob.waitFor();
  await job.getByRole("heading", { name: "Last replay batch", exact: true }).waitFor();
  assert.equal(await selectJob.inputValue(), overlap.dataset_id);
  const batches = await selectJob.locator("option").evaluateAll(nodes =>
    nodes.map(el => [el.value, el.label.replace(/^.*? IST · /, "")]));
  assert.equal(batches.length, 4);
  assert.equal(batches[0][0], overlap.dataset_id);
  assert.deepEqual(Object.fromEntries(batches), {
    a30f43f1751543e05b8926cfda40aedbfaa54d979a1edeaab215d5a372fea2a1: "Payment failures",
    "0f6ad80c682e587fbecab70a329c8886f70153964c3d702391f3510d295f63fa": "Healthy traffic",
    "50368120a3c2045cd00dcd5fe8fb2e683f1f619dd8aa1cf838f9deaf13c039a8": "Slow checkout",
    "3625587fce91f19d2eb33ad9802a9afdc2dcdef7371aaf5227a229b6d0d16665": "Previously investigated logs",
  });
  assert.deepEqual(await job.locator(".overviewCounts dd").allTextContents(), ["223", "2", "0", "1"]);
  assert.match(await job.locator("time").first().getAttribute("datetime"), /^\d{4}-\d\d-\d\dT/);
  await availabilityGraph.getByText(/27\s*%/).first().waitFor();
  await availabilityGraph.getByText(/71\s*%/).first().waitFor();
  await availabilityGraph.getByText("Trigger ≥ 5.2%", { exact: true }).waitFor();
  await availabilityGraph.getByText("Trigger ≤ 88.6%", { exact: true }).waitFor();
  await latencyGraph.getByText(/8\s*s/).first().waitFor();
  await latencyGraph.getByText(/64\s*\/\s*64/).first().waitFor();
  await latencyGraph.getByText("Trigger ≥ 4 s", { exact: true }).waitFor();
  await screenshot("overview-last-ingestion");
  for (const [layer, metric, why, owner, line] of [
    [job, /Gateway 504 rate/i, "Reused investigation", availability, 2088],
    [job, /Payment success/i, "Reused investigation", availability, 4857],
    [availabilityGraph, /Gateway 504 rate/i, "Reused investigation", availability, 2088],
    [availabilityGraph, /Payment success/i, "Reused investigation", availability, 4857],
    [latencyGraph, /Checkout p95/i, "New investigation", latency, 46817],
    [latencyGraph, /Busy payment workers/i, "New investigation", latency, 46693],
  ]) {
    await assertTrigger(layer, metric, why, owner, line);
  }

  await selectJob.selectOption(availability.dataset_id);
  await assertTrigger(job, /Payment success/i, "New investigation", availability, 4857);
  await assertTrigger(job, /Gateway 504 rate/i, "New investigation", availability, 2088);
  await screenshot("overview-original-trigger");
  await selectJob.selectOption(latency.dataset_id);
  await assertTrigger(job, /Checkout p95/i, "New investigation", latency, 46817);
  await assertTrigger(job, /Busy payment workers/i, "New investigation", latency, 46693);
  const [quiet] = batches.find(([, title]) => title === "Healthy traffic");
  await selectJob.selectOption(quiet);
  await job.getByText("No rule triggers in this replay batch.", { exact: true }).waitFor();
  assert.equal(await detail.count(), 0);

  await selectJob.selectOption(overlap.dataset_id);
  const link = await assertTrigger(job, /Gateway 504 rate/i, "Reused investigation", availability, 2088);
  await screenshot("overview-reused-trigger");
  await link.click();
  await page.waitForURL(u => u.pathname === "/v1.html" && u.searchParams.get("investigation") === availability.investigation_id);
  await page.locator(".turn").first().waitFor();
  await page.locator(".review-card").waitFor();

  await page.goto(url);
  const toggleComparison = page.locator("summary").filter({ hasText: /^Detector comparison$/ });
  await toggleComparison.click();
  const comparison = page.getByRole("region", { name: "Detector comparison", exact: true });
  const diagram = comparison.getByRole("img", { name: /rules.*svm/i });
  await diagram.waitFor();
  const src = await diagram.evaluate(async img => {
    await img.decode();
    return img.currentSrc;
  });
  assert.equal(new URL(src).origin, origin);
  const fullSize = comparison.getByRole("link", { name: "Open full-size diagram", exact: true });
  await fullSize.waitFor();
  const asset = new URL(await fullSize.getAttribute("href"), page.url());
  assert.equal(asset.origin, origin);
  assert.equal(asset.href, src);
  const response = await page.request.get(asset.href, { maxRedirects: 0 });
  assert.equal(response.status(), 200);
  assert.match(response.headers()["content-type"] || "", /^image\//);
  await diagram.scrollIntoViewIfNeeded();
  await screenshot("overview-detector-comparison");
  await toggleComparison.click();
  await page.evaluate(() => scrollTo(0, 0));
  const dark = page.getByRole("button", { name: "Switch to dark mode" });
  if (await dark.count()) await dark.click();
  await page.getByRole("button", { name: "Switch to light mode" }).waitFor();
  await page.setViewportSize({ width: 375, height: 850 });
  assert.equal(await page.evaluate(() => document.documentElement.dataset.theme), "dark");
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "Mobile layout must fit the viewport");
  await screenshot("overview-mobile-dark");

  // Isolate the no-data UI case from the four real receipts. The override is browser-local.
  await page.route("**/api/v1/proactive/overview", route => route.fulfill({
    json: { available: true, mode: "replay", runs: [], signals: [] },
  }));
  await page.reload();
  await page.getByText("No replay batches yet.", { exact: true }).waitFor();
  assert.equal(await selectJob.count(), 0);
  assert.equal(await detail.count(), 0);
  assert.equal(await availabilityGraph.count(), 0);
  assert.deepEqual(errors, []);
  assert.deepEqual(mutations, []);
});
