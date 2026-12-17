// Read-only browser acceptance for the running, seeded local replay (or operator-approved feed).
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { chromium } = require("playwright");
const { resolve } = require("node:path");
const { mkdir, writeFile } = require("node:fs/promises");
const base = "http://127.0.0.1:" + (process.env.PAYLOOM_PORT || 8080);
const shadowLabels = {
  flagged: "Flagged",
  normal: "Normal",
  unavailable: "Unavailable",
};

test("proactive replay exposes spike and quiet windows, trace, graph and human review", async (t) => {
  const browser = await chromium.launch({
    executablePath:
      process.env.PAYLOOM_CHROME ||
      "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    args: ["--no-proxy-server"],
  });
  t.after(() => browser.close());
  const page = await browser.newPage({
    viewport: { width: 1440, height: 960 },
    timezoneId: "Asia/Kolkata",
  });
  const errors = [],
    posts = [];
  page.on("pageerror", (e) => errors.push(e.message));
  page.on("request", (r) => {
    if (r.method() === "POST") posts.push(r.url());
  });
  page.setDefaultTimeout(15000);
  const artifactDir = process.env.PAYLOOM_PROACTIVE_SCREENSHOTS;
  async function screenshot(name) {
    if (artifactDir) {
      await mkdir(artifactDir, { recursive: true });
      await page.screenshot({ path: resolve(artifactDir, name + ".png") });
    }
  }
  const pathname = "/api/v1/proactive";
  async function rows(query) {
    const result = await page.request.get(base + pathname + "?" + query);
    assert.equal(result.status(), 200);
    return result.json();
  }
  await page.goto(base);
  const manualHash = new URL(page.url()).hash;
  const draft = "Keep this manual incident draft";
  await page.locator("#question").fill(draft);
  const mode = page.getByRole("combobox", { name: "Workspace mode" });
  const sidebar = page.getByRole("complementary", { name: "Proactive sidebar" });
  const goInbox = () => mode.selectOption({ label: "Proactive Warroom" });
  await goInbox();
  await page.getByRole("heading", { name: "Incidents", exact: true }).waitFor();
  if (process.env.PAYLOOM_REPLAY_READY_MARKER) {
    const empty = await rows("limit=1");
    assert.equal(empty.cases.length, 0);
    assert.equal(empty.window_total, 0);
    await writeFile(
      process.env.PAYLOOM_REPLAY_READY_MARKER,
      "publish approved fixture\n",
      { flag: "wx" },
    );
    await sidebar.locator('#rail-runs a').first().waitFor({ timeout: 90000 });
    t.diagnostic(
      "The rendered inbox acquired cases after READY while no question was submitted.",
    );
  }
  const day = process.env.PAYLOOM_PROACTIVE_TEST_DAY || "2026-10-14";
  async function samples(rule, startTime, endTime) {
    const start = day + "T" + startTime,
      end = day + "T" + endTime;
    const data = await rows(
      new URLSearchParams({
        rule,
        start: start + ":00+05:30",
        end: end + ":00+05:30",
        limit: "25",
      }),
    );
    return { data, start, end };
  }
  const spikeRange = await samples("flagged", "02:06", "02:08");
  const quietRange = await samples("clear", "05:00", "05:02");
  const spikes = spikeRange.data,
    quiet = quietRange.data;
  assert.equal(spikes.available, true);
  assert.ok(
    spikes.windows.length > 0,
    "Replay must contain rule-qualified spike windows",
  );
  assert.ok(
    quiet.windows.length > 0,
    "Replay must contain observed control windows",
  );
  const linked = spikes.cases.find(
    (c) => c.family === "checkout_availability" && c.investigation_id,
  );
  assert.ok(linked, "Replay must contain a linked availability case");
  const controls = [
    ["flagged", spikeRange, "Spike"],
    ["clear", quietRange, "No rule breach"],
  ];
  await mode.selectOption({ label: "War Room" });
  assert.equal(await page.locator("#question").inputValue(), draft);
  assert.ok([manualHash, "#chat"].includes(new URL(page.url()).hash));
  await goInbox();
  await page.getByText("Detector comparison", { exact: true }).click();
  for (const [verdict, interval, expected] of controls) {
    const { data, start, end } = interval;
    await page.locator(".timeFilters summary").click();
    await page.getByLabel("From (local time)", { exact: true }).fill(start);
    await page.getByLabel("Until (local time)", { exact: true }).fill(end);
    await page.getByRole("button", { name: "Apply", exact: true }).click();
    await page.locator(".timeFilters summary").click();
    await page.getByLabel("Rule verdict").selectOption(verdict);
    const row = page.locator(".windowTable tbody tr").first();
    await row.getByText(expected, { exact: true }).waitFor();
    await page.waitForFunction(
      ({ total, stamp }) => {
        const table = document.querySelector(".windowTable");
        return (
          table?.getAttribute("aria-busy") === "false" &&
          table.querySelectorAll("tbody tr").length === total &&
          table.querySelector("time")?.getAttribute("datetime") === stamp
        );
      },
      { total: data.windows.length, stamp: data.windows[0].start },
    );
    const rendered = page.locator(".windowTable tbody tr");
    assert.equal(await rendered.count(), data.windows.length);
    for (const [index, sample] of data.windows.entries()) {
      const actual = rendered.nth(index);
      assert.equal(
        await actual.locator("td:first-child strong").innerText(),
        sample.service,
      );
      assert.equal(
        await actual.locator("time").getAttribute("datetime"),
        sample.start,
      );
      assert.equal(
        await actual.locator("td").nth(2).locator(".verdict").innerText(),
        shadowLabels[sample.shadow.verdict],
      );
      if (sample.shadow.verdict === "unavailable")
        assert.doesNotMatch(await actual.innerText(), /Score [\d.]+/);
      else
        assert.ok(
          (await actual.innerText()).includes(
            "Score " + sample.shadow.score.toFixed(3),
          ),
        );
    }
    if (verdict === "clear") {
      await page
        .locator(".comparison")
        .evaluate((section) => section.scrollIntoView({ block: "start" }));
    }
    await screenshot(verdict === "flagged" ? "spike-window" : "quiet-window");
    await row.getByText("Measurements", { exact: true }).click();
    await row.getByText("Coverage", { exact: true }).waitFor();
    t.diagnostic(
      JSON.stringify({
        window: start,
        rule: verdict,
        shadow: data.windows.map(({ service, shadow }) => ({
          service,
          ...shadow,
        })),
      }),
    );
  }
  await page.locator(".timeFilters summary").click();
  await page.getByRole("button", { name: "Clear", exact: true }).click();
  await page.locator(".timeFilters summary").click();
  const shadowOnly = await rows("rule=clear&shadow=flagged&limit=25");
  if (shadowOnly.window_total) {
    await page.getByLabel("Shadow verdict").selectOption("flagged");
    const first = page.locator(".windowTable tbody tr").first();
    await first
      .locator("td")
      .nth(2)
      .getByText("Flagged", { exact: true })
      .waitFor();
    assert.equal(
      await first.locator("td").nth(1).locator(".verdict").innerText(),
      "No rule breach",
    );
    assert.deepEqual(
      shadowOnly.cases.map((item) => item.id),
      spikes.cases.map((item) => item.id),
    );
    t.diagnostic(
      "Read " +
        shadowOnly.window_total +
        " shadow-only flags with the original case set.",
    );
  }
  await page.getByLabel("Rule verdict").selectOption("");
  await page.getByLabel("Shadow verdict").selectOption("unavailable");
  const uncovered = await rows("shadow=unavailable&limit=25");
  if (uncovered.window_total) {
    const cell = page
      .locator(".windowTable tbody tr")
      .first()
      .locator("td")
      .nth(2);
    await cell.getByText("Unavailable", { exact: true }).waitFor();
    assert.doesNotMatch(await cell.innerText(), /Score [\d.]+/);
    assert.ok(
      (await cell.innerText()).includes(
        uncovered.windows[0].shadow.reason.replace(/[_-]/g, " "),
      ),
    );
  }
  await sidebar.locator('a[href="#/proactive/' + linked.id + '"]').click();
  await page.getByRole("heading", { name: linked.summary }).waitFor();
  await page.getByText("Trigger evidence", { exact: true }).waitFor();
  const event = linked.evidence[0];
  await page.locator(".sourceEvent summary").first().click();
  await page.getByText(event.event_id, { exact: true }).first().waitFor();
  await page.reload();
  await page.getByRole("heading", { name: linked.summary }).waitFor();
  await page.getByRole("link", { name: "Open investigation" }).click();
  const selected = new URL(page.url());
  assert.equal(selected.pathname, "/v1.html");
  assert.equal(
    selected.searchParams.get("investigation"),
    linked.investigation_id,
  );
  await page.locator(".turn").first().waitFor();
  await page.locator(".review-card").waitFor();
  assert.ok((await page.locator(".review-card button:enabled").count()) > 0);
  await screenshot("graph-review");
  const source = page
    .getByRole("button", { name: "Source 1", exact: true })
    .first();
  await source.click();
  await page
    .locator("dialog[open]")
    .getByText("Event ID", { exact: true })
    .waitFor();
  await page
    .locator("dialog[open]")
    .getByRole("button", { name: "Close source" })
    .click();
  await page
    .getByRole("button", { name: "Request trace", exact: true })
    .click();
  await page.locator(".evidencePane .event").first().waitFor();
  await page.getByRole("link", { name: "Back to Proactive Warroom" }).click();
  await page.getByRole("heading", { name: linked.summary }).waitFor();
  await mode.selectOption({ label: "War Room" });
  assert.equal(await page.locator("#question").inputValue(), draft);
  await goInbox();
  await sidebar.getByRole("link", { name: "Incidents", exact: true }).click();
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByRole("button", { name: "Open sidebar", exact: true }).click();
  await sidebar.getByRole("link", { name: "Chats", exact: true }).click();
  await page.getByRole("heading", { name: "Chats", exact: true }).waitFor();
  assert.ok(await mode.isVisible());
  await page.getByRole("button", { name: "Open sidebar", exact: true }).click();
  await sidebar.getByRole("link", { name: "Incidents", exact: true }).click();
  await page.getByText("Detector comparison", { exact: true }).click();
  await page.getByRole("heading", { name: "Detector comparison" }).waitFor();
  assert.equal(
    await page.evaluate(
      () => document.documentElement.scrollWidth > innerWidth,
    ),
    false,
  );
  assert.deepEqual(
    posts,
    [],
    "Browsing proactive and review screens must not create investigations or submit actions",
  );
  assert.deepEqual(errors, []);
});
