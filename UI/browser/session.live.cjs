// Opt-in. Creates real sessions and invokes OCI on the configured two-day dataset.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { chromium } = require("playwright");
const { readFile } = require("node:fs/promises");
const base = "http://127.0.0.1:" + (process.env.PAYLOOM_PORT || 8080);

async function summaryPdf(page, name) {
  const [file] = await Promise.all([
    page.waitForEvent("download"),
    page.locator(".pdfDownload").click(),
  ]);
  if (process.env.PAYLOOM_PDF_TEST_DIR)
    await file.saveAs(require("node:path").join(process.env.PAYLOOM_PDF_TEST_DIR, name));
  const { getDocument } = await import("pdfjs-dist/legacy/build/pdf.mjs");
  const data = new Uint8Array(await readFile(await file.path()));
  const pdf = await getDocument({ data, useSystemFonts: true }).promise;
  try {
    assert.equal(pdf.numPages, 1);
    const content = await (await pdf.getPage(1)).getTextContent();
    const text = content.items.map((i) => i.str).join(" ").replace(/\s+/g, " ");
    assert.match(text, /Incident summary.*Suggested runbook/);
    assert.doesNotMatch(text, /Evidence timeline|· L\d+|\[E\d+\]|Merchant checkout request received/);
    return { text, filename: file.suggestedFilename() };
  } finally {
    await pdf.destroy();
  }
}

test("Docker session, evidence, trace, history, reports and browser isolation", async (t) => {
  const browser = await chromium.launch({
    executablePath:
      process.env.PAYLOOM_CHROME ||
      "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    args: ["--no-proxy-server"],
  });
  t.after(() => browser.close());
  const page = await browser.newPage({
    viewport: { width: 1440, height: 960 },
  });
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));
  page.setDefaultTimeout(15000);
  const el = (s) => page.locator(s).first();
  const click = (s) => el(s).click();
  const wait = async () => {
    await el(".turn:last-child .reply").waitFor({ timeout: 130000 });
    const reason = await page
      .locator(".turn:last-child [role=alert]")
      .allTextContents();
    assert.deepEqual(reason, []);
  };
  const ask = async (q) => {
    const n = await page.locator(".turn").count();
    await el("#question").fill(q);
    await el("#question").press("Enter");
    await page.locator(".turn").nth(n).waitFor();
    await wait();
  };
  await page.goto(base);
  await el("#rail .saved").waitFor();
  assert.equal(await page.locator("#rail").getByText("Payment logs").count(), 0);
  await click("#modelPicker:enabled");
  await click('.modelChoice:has-text("Gemini")');
  await click(".starter");
  await el(".working .milestones li").waitFor();
  await wait();
  const toggle = el(".reply .activity-toggle");
  assert.equal(await toggle.getAttribute("aria-expanded"), "false");
  assert.equal(await page.locator(".milestones").count(), 0);
  await toggle.click();
  assert.match(await el(".reply .milestones").innerText(), /Citation check/);
  assert.ok(await el(".activity-box + .evidenceGrid").isVisible());
  await toggle.click();
  assert.equal(await toggle.getAttribute("aria-expanded"), "false");
  const url = page.url();
  const label = await el(".lineTop").textContent();
  if (/Oracle · direct evidence/.test(label)) {
    assert.match(await el(".uncertain").innerText(), /OCI assessment unavailable/);
  } else {
    assert.match(label, /Gemini/);
  }
  assert.match(await el(".runbook").innerText(), /RB-07/);
  await click('.evidencePane [aria-label="Search scope"]');
  await el('dialog:has-text("Payment logs")').waitFor();
  await page.keyboard.press("Escape");
  await click(".meter");
  await el('dialog:has-text("Original log line")').waitFor();
  await page.keyboard.press("Escape");
  const lineCount = Number(await el(".evidenceTab sup").textContent());
  const highlights = await page.locator(".event").count();
  assert.ok(await el('.eventStatus[aria-label="INFO"] [data-glyph="info"]').isVisible());
  if (highlights < lineCount)
    assert.match(await el(".evidencePane").innerText(), /key events/);
  await click('.evidenceTab:has-text("All logs")');
  assert.equal(await page.locator(".logRow").count(), lineCount);
  await el("#scroll").evaluate((n) => (n.scrollTop += 850));
  await page.waitForFunction(
    () =>
      document.querySelector(".impactPanel").getBoundingClientRect().top < 150,
  );
  assert.ok((await el(".impactPanel").boundingBox()).y >= 0);
  await click('.evidenceTab:has-text("Request trace")');
  await el(".traceChoice, .boxHead code").waitFor();
  await click(".spanBar");
  await click("dialog summary");
  await el('dialog pre:has-text("event_id")').waitFor();
  await click('button:has-text("Use this trace")');
  const trace = await el(".pin code").textContent();
  await page.reload();
  assert.equal(await el(".pin code").textContent(), trace);
  await ask("Show this trace");
  assert.equal(await el(".turn:last-child .boxHead code").textContent(), trace);
  await click('[aria-label="Clear trace"]');
  await el(".pin").waitFor({ state: "hidden" });
  await ask("Show E1");
  assert.equal(await page.locator(".turn:last-child .event").count(), 1);
  await ask("how does this affect the customers?");
  const last = page.locator(".turn").last();
  assert.equal(await last.locator(".meter").count(), 2);
  assert.match(await last.innerText(), /98.6% to 71%/);
  assert.match(await last.innerText(), /0.2% to 27%/);
  await last.locator(".meter.payment").click();
  await el('dialog:has-text("Original log line")').waitFor();
  await page.keyboard.press("Escape");
  await page.reload();
  await el(".turn:last-child .meter").waitFor();
  await ask("What changed before this happened?");
  assert.match(await last.innerText(), /50 to 5/);
  assert.equal(await last.locator(".diff").count(), 1);
  await ask("Show the full timeline");
  assert.equal(await last.locator(".event").count(), lineCount);
  await ask("Why did payments fail at 5 a.m.?");
  assert.match(await last.innerText(), /Insufficient evidence/);
  assert.equal(await last.locator(".runbook").count(), 0);
  await click("#reportButton");
  await el("#pdfPages canvas").waitFor();
  await click('[aria-label="Zoom in"]');
  await click('[aria-label="Fit page width"]');
  assert.equal(await el("#pageNumber").innerText(), "1 / 1");
  assert.ok(await el('[aria-label="Next page"]').isDisabled());
  await click('.reportSide .entry:has-text("Version 1")');
  await el("#pdfPages canvas").waitFor();
  const { text, filename } = await summaryPdf(page, "night.pdf");
  assert.match(filename, /v1\.pdf$/);
  assert.match(text, /50 to 5.*HTTP 504.*Customer impact.*98.6%.*71%/);
  assert.match(text, /RB-07.*Roll back last config change.*Verify the previous pool limit/);
  assert.doesNotMatch(text, /Approved RB/);
  await click(".reportSide .cite");
  await el('dialog:has-text("Original log line")').waitFor();
  await page.keyboard.press("Escape");
  await el("#pdfPages canvas").waitFor();
  await click('dialog [aria-label="Close"]');
  await click(".navAction.new");
  await el("#suggestions").waitFor();
  await click('button:has-text("Search chats")');
  await el("#query").fill("Why did payments");
  await el("#query").press("Enter");
  await el(".turn").waitFor();
  assert.equal(page.url(), url);
  await click('button:has-text("Incident reports")');
  await click("dialog .entry");
  await el("#pdfPages canvas").waitFor();
  await click('dialog [aria-label="Close"]');
  await click(".brandRow .themeToggle");
  await page.setViewportSize({ width: 390, height: 844 });
  await click("#toggle");
  await click("#rail .threadName");
  await click("#reportButton");
  await el("#pdfPages canvas").waitFor();
  assert.equal(
    await page.evaluate(
      () => document.documentElement.scrollWidth > window.innerWidth,
    ),
    false,
  );
  const other = await browser.newContext();
  const id = url.split("/sessions/")[1].split("/")[0];
  const res = await other.request.get(base + "/api/v1/sessions/" + id);
  assert.equal(res.status(), 404);
  await page.goto(base);
  for (const [index, selector] of [
    [1, ".meter"],
    [2, ".spanBar"],
  ]) {
    await page.locator(".starter").nth(index).click();
    await wait();
    await el(selector).waitFor();
    await click("#toggle");
    await click(".navAction.new");
    await el("#suggestions").waitFor();
  }
  assert.deepEqual(errors, []);
});

test("Runbook review records an engineer decision and preserves earlier reports", async (t) => {
  const browser = await chromium.launch({
    executablePath: process.env.PAYLOOM_CHROME || "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    args: ["--no-proxy-server"],
  });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 960 }, colorScheme: "dark" });
  page.setDefaultTimeout(20000);
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  const form = page.locator(".runbook");
  async function ask(q) {
    await page.goto(base);
    await page.locator("#question").fill(q);
    await page.locator("#question").press("Enter");
    await form.waitFor();
  }
  await ask("Did the ledger lose entries this afternoon?");
  assert.match(await form.locator(".risk.high").innerText(), /High risk/);
  assert.match(await page.locator(".finding").innerText(), /312 distinct payments/);
  await form.locator("input").fill("RB-12");
  assert.ok(await form.locator(".approve").isDisabled());
  await form.locator("input").fill("RB-15");
  await form.locator(".approve").click();
  await page.getByText("Runbook review", {exact:true}).waitFor();
  await page.reload();
  assert.match(await form.locator("strong").innerText(), /Approved/);
  await page.locator("#reportButton").click();
  await page.locator("#pdfPages canvas").first().waitFor();
  const { text } = await summaryPdf(page, "ledger.pdf");
  assert.match(text, /312 distinct payments.*RB-15.*HIGH RISK.*Approved RB-15.*No action was executed/);
  assert.equal(await page.locator(".reportSide .entry").count(), 2);
  await page.locator('dialog [aria-label="Close"]').click();
  await ask("Why were merchants getting 401s this morning?");
  const markers = page.locator(".eventStatus");
  assert.deepEqual(await markers.evaluateAll(nodes => nodes.map(node => [
    node.getAttribute("aria-label"), node.querySelector("svg").dataset.glyph,
  ])), [["ERROR", "fail"], ["ERROR", "fail"], ["WARN", "alert"]]);
  await markers.first().click();
  await page.locator('dialog:has-text("Original log line")').waitFor();
  await page.keyboard.press("Escape");
  await form.getByRole("button", {name:"Reject RB-09"}).click();
  assert.match(await form.locator("strong").innerText(), /Rejected/);
  await ask("Why were merchants getting 401s this morning?");
  await form.locator(".approve").click();
  await page.getByText("Runbook review", {exact:true}).waitFor();
  await page.reload();
  await page.locator("#question").fill("how big was the impact?");
  await page.locator("#question").press("Enter");
  const impact = page.locator(".turn").nth(2);
  await impact.locator(".reply").waitFor({ timeout: 60000 });
  assert.match(await impact.locator(".lineTop").innerText(), /Gemini/);
  assert.match(await impact.locator(".answer-text").innerText(), /HTTP 401.*5 distinct.*unique merchants/);
  assert.equal(await impact.locator(".answer-text .ref").count(), 5);
  await impact.locator(".activity-toggle").click();
  assert.match(await impact.locator(".milestones").innerText(), /Impact Analyst/);
  await impact.locator(".answer-text .ref").last().click();
  await page.locator('dialog:has-text("Original log line")').waitFor();
  await page.keyboard.press("Escape");
  await page.setViewportSize({ width: 390, height: 844 });
  await ask("Why was checkout slow at 8pm?");
  await form.locator("select").selectOption("RB-03");
  await form.getByRole("button", {name:"Approve alternative"}).click();
  await page.getByText(/Replaces RB-12/).waitFor();
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
  assert.deepEqual(errors, []);
});
