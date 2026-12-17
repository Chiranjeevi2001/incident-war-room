const { test } = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { resolve } = require("node:path");
const { runInNewContext } = require("node:vm");
const { transformSync } = require("esbuild");

const { code } = transformSync(
  readFileSync(resolve(__dirname, "../src/sessionNavigation.ts"), "utf8"),
  { loader: "ts", format: "cjs" },
);
const saved = "4c8b1f2e-8e06-40aa-9a62-df782dda5265";

function route(hash) {
  const context = { URLSearchParams, module: {}, location: { hash }, sessionStorage: { getItem: () => saved } };
  runInNewContext(code, context);
  return context.module.exports.readRoute();
}

test("a generic chat link offers a choice even with a remembered session", () => {
  const result = route("#chat");
  assert.equal(result.view, "rooms");
  assert.equal(result.sid, "");
});

test("a saved conversation URL opens exactly that session", () => {
  const id = "ea3e3f8e-4db3-4c8f-9afb-cece63eca24b";
  const result = route(`#/rooms/INC-001/sessions/${id}/conversation`);
  assert.equal(result.view, "chat");
  assert.equal(result.sid, id);
});

test("a proactive case bookmark restores the exact case separately from manual sessions", () => {
  const id = "7b".repeat(32);
  assert.equal(route("#/proactive").view, "proactive");
  const opened = route("#/proactive/" + id);
  assert.equal(opened.caseId, id);
  assert.equal(opened.sid, "");
  assert.equal(route("#/proactive/../../manual").view, "rooms");
});

test("proactive sidebar deep links preserve their section and case", () => {
  for (const tab of ["chats", "review", "reports"]) {
    const result = route("#/proactive/payments-001?tab=" + tab);
    assert.equal(result.view, "proactive");
    assert.equal(result.caseId, "payments-001");
    assert.equal(result.tab, tab);
    assert.equal(result.sid, "");
  }
  assert.equal(route("#/proactive?tab=unknown").tab, "runs");
});
