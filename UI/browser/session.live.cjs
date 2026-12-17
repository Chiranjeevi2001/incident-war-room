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
    assert.match(text, /Incident summary.*Timeline highlights.*IST.*Suggested runbook/);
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
  const options = await page.locator(".modelChoice b").allTextContents();
  assert.ok(options.includes("OCI · Gemini 2.5 Flash-Lite") && options.includes("OCI · Grok 4.20"));
  await page.locator("#modelMenu").getByText("OCI · Gemini 2.5 Flash", {exact:true}).click();
  await click(".starter");
  await el(".working .milestones li").waitFor();
  await wait();
  const toggle = el(".reply .activity-toggle");
  assert.equal(await toggle.getAttribute("aria-expanded"), "false");
  assert.equal(await page.locator(".milestones").count(), 0);
  await toggle.click();
  const steps = await page.locator(".reply .milestones strong").allTextContents();
  assert.ok(!steps.includes("Skeptic"));
  assert.ok(steps.indexOf("Timeline Builder") > steps.indexOf("Evidence assessment"));
  assert.ok(steps.indexOf("Evidence check") > steps.indexOf("Timeline Builder"));
  assert.deepEqual(steps.slice(-2), ["Runbook recommendation", "Citation check"]);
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
  const region = el(".logRows");
  const panel = el(".impactPanel");
  const before = await panel.boundingBox();
  assert.ok(await region.evaluate((n) => {
    n.scrollTop = n.scrollHeight;
    const css = getComputedStyle(n);
    return n.scrollTop > 0 && css.overflowY === "auto" && css.borderTopWidth === "0px";
  }));
  assert.equal((await panel.boundingBox()).y, before.y);
  await page.locator(".logRow").last().click();
  await el('dialog:has-text("Original log line")').waitFor();
  await page.keyboard.press("Escape");
  await click('.evidenceTab:has-text("Request trace")');
  await el(".traceChoice, .boxHead code").waitFor();
  await click(".requestStep");
  await click("dialog summary");
  await el('dialog pre:has-text("event_id")').waitFor();
  await click('button:has-text("Use this trace")');
  const trace = await el(".pin code").textContent();
  await page.reload();
  assert.equal(await el(".pin code").textContent(), trace);
  await el(".activity-toggle").click();
  assert.deepEqual(await page.locator(".milestones strong").allTextContents(), steps);
  await el(".activity-toggle").click();
  await ask("Show this trace");
  assert.equal(await el(".turn:last-child .boxHead code").textContent(), trace);
  await page.locator(".turn:last-child .activity-toggle").click();
  const traceSteps = await page.locator(".turn:last-child .milestones strong").allTextContents();
  assert.ok(traceSteps.includes("Timeline Builder"));
  assert.ok(!traceSteps.includes("Evidence assessment") && !traceSteps.includes("Runbook recommendation"));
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
  assert.match(text, /Configuration changed.*No database connections were free.*Checkout timed out/);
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
    [2, ".requestStep"],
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

test("Customer update keeps the login incident and copies only the unconfirmed-status draft", async (t) => {
  const browser = await chromium.launch({
    executablePath: process.env.PAYLOOM_CHROME || "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    args: ["--no-proxy-server"],
  });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 960 } });
  // Keep the test out of the user's clipboard.
  await page.addInitScript(() => {
    Object.defineProperty(navigator, "clipboard", {value: {writeText: async text => { window.copied = text; }}});
  });
  await page.goto(base);
  const ask = async (question) => {
    const next = page.locator(".turn").nth(await page.locator(".turn").count());
    await page.locator("#question").fill(question);
    await page.locator("#question").press("Enter");
    await next.locator(".reply").waitFor();
    return next;
  };
  const login = await ask("Why were users not able to login in the morning");
  assert.match(await login.locator(".finding").innerText(), /certificate expired/);
  const reply = await ask("How should I communicate the fix with the customers?");
  const answer = reply.locator(".answer-text");
  assert.match(await answer.innerText(), /Customer update[\s\S]*Recovery is unconfirmed[\s\S]*Only after verification/);
  assert.equal(await answer.locator(".ref").count(), 3);
  await page.reload();
  await reply.getByRole("button", {name:"Copy customer update"}).click();
  const copied = await page.evaluate(() => window.copied);
  assert.equal(copied, await answer.locator("p").first().innerText());
  assert.match(copied, /signing in to PayLoom around 09:14 IST/);
  assert.doesNotMatch(copied, /renewed|working again|auth-svc|RB-|\[E|401|###/);
  await page.setViewportSize({ width: 390, height: 844 });
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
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
  await page.locator(".activity-toggle").click();
  assert.deepEqual(await page.locator(".milestones strong").allTextContents(), [
    "Incident Commander", "Evidence Retriever", "Incident analysis", "Timeline Builder",
    "Evidence check", "Runbook recommendation", "Citation check",
  ]);
  await page.locator(".activity-toggle").click();
  await page.getByRole("button", {name:"Request trace"}).click();
  const journey = page.locator(".journey");
  await journey.locator("h3").waitFor();
  assert.match(await journey.innerText(), /Payment authorized, but the ledger write failed/);
  assert.equal(await journey.locator(".requestStep").count(), 9);
  assert.equal(await journey.locator("option").count(), 312);
  assert.match(await journey.locator(".requestSteps").textContent(),
    /Checkout started.*Payment authorized.*Database rejected.*400 ms.*800 ms.*failed after 3 attempts/);
  const first = await journey.locator("time").first().textContent();
  await journey.locator("select").selectOption({index:1});
  await journey.locator("h3").waitFor();
  assert.notEqual(await journey.locator("time").first().textContent(), first);
  await journey.locator(".requestStep").first().click();
  await page.getByText("Use this trace").click();
  await page.locator(".pin code").waitFor();
  assert.equal(await page.locator(".pin code").textContent(), await journey.locator("option:checked").textContent());
  await page.getByLabel("Clear trace").click();
  await page.locator(".pin").waitFor({state:"hidden"});
  await page.getByRole("button", {name:"Timeline", exact:true}).click();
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
  assert.match(text, /Database switch started.*Ledger retries ran out.*New database primary accepted writes/);
  assert.match(text, /312 distinct payments.*RB-15.*HIGH RISK.*Approved RB-15.*No action was executed/);
  assert.equal(await page.locator(".reportSide .entry").count(), 2);
  await page.locator('dialog [aria-label="Close"]').click();
  await page.locator("dialog").waitFor({ state: "hidden" });
  await page.locator("#question").fill("what was the customer impact for this?");
  await page.locator("#send").click();
  const follow = page.locator(".turn").nth(2);
  await follow.locator(".answer-text h3").first().waitFor({timeout: 60000});
  const answer = await follow.locator(".answer-text").innerText();
  assert.match(answer, /312 distinct payments[\s\S]*What customers may have seen[\s\S]*transaction history/);
  assert.match(answer, /cannot confirm/);
  assert.doesNotMatch(answer, /312 customers|###|\*\*/);
  assert.equal(await follow.locator(".answer-text .ref").count(), 5);
  assert.ok(await follow.locator(".answer-text li").count() >= 1);
  await follow.locator(".evidenceTab").last().click();
  assert.equal(await follow.locator(".logRow").count(), 315);
  assert.ok(await follow.locator(".eventScroll").evaluate(n => n.scrollHeight > n.clientHeight));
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
  assert.match(await impact.locator(".answer-text").innerText(), /HTTP 401.*5 distinct[\s\S]*unique merchants/);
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
