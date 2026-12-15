// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");

const source = fs.readFileSync(path.join(__dirname, "../../src/codecoverage_agent/web/assets/app.js"), "utf8");
const end = source.indexOf('elements["intake-form"].addEventListener');
assert.ok(end > 0);

function harness(respond) {
  const calls = [];
  const context = vm.createContext({
    document: { getElementById: () => ({}) },
    setTimeout: (callback) => { callback(); return 0; },
    clearTimeout() {},
    clearInterval() {},
    URL,
  });
  vm.runInContext(source.slice(0, end), context);
  context.api = async (url, options = {}) => {
    calls.push([options.method || "GET", url]);
    return respond(url, options);
  };
  context.render = () => {};
  context.toast = () => {};
  const state = vm.runInContext("state", context);
  state.analysis = { run_id: "run-1", status: "completed" };
  state.selectedGapApiIds = new Set(["gap"]);
  return { context, state, calls };
}

test("gap analysis is submitted once and polled until the artifact is ready", async () => {
  let polls = 0;
  const h = harness((url, options) => {
    if (options.method === "POST") return { status: "running", error: null };
    if (url.endsWith("/status")) return { status: ++polls < 3 ? "running" : "completed", error: null };
    return { runId: "run-1", suggestions: [] };
  });
  await h.context.analyzeSelectedTestGaps();
  assert.deepEqual(h.calls.map((call) => call.join(" ")), [
    "POST /api/runs/run-1/test-gaps",
    "GET /api/runs/run-1/test-gaps/status",
    "GET /api/runs/run-1/test-gaps/status",
    "GET /api/runs/run-1/test-gaps/status",
    "GET /api/runs/run-1/test-gaps",
  ]);
  assert.equal(h.state.gapAnalysis.runId, "run-1");
  assert.equal(h.state.gapAnalyzing, false);
  assert.equal(h.state.gapError, null);
});

test("each API answer is shown while the others are still running", async () => {
  const first = { apiNodeId: "a", apiLabel: "a()" };
  const statuses = [
    { status: "running", error: null, apiNodeIds: ["a", "b"], suggestions: [], failures: [] },
    { status: "running", error: null, apiNodeIds: ["a", "b"], suggestions: [first], failures: [], evidenceManifest: [{ refId: "r", filePath: "a.c" }] },
    { status: "completed", error: null, apiNodeIds: ["a", "b"], suggestions: [first], failures: [] },
  ];
  const seen = [];
  const h = harness((url, options) => {
    if (options.method === "POST") return { status: "running", error: null };
    if (url.endsWith("/status")) return statuses.shift();
    return { runId: "run-1", suggestions: [first], failures: [{ apiNodeId: "b", apiLabel: "b()", error: "timed out" }] };
  });
  h.context.render = () => seen.push(h.state.gapProgress && [
    h.state.gapProgress.suggestions.map((item) => item.apiNodeId), h.state.gapProgress.evidenceManifest.length,
  ]);
  await h.context.analyzeSelectedTestGaps();
  // The cited files arrive with each answer.
  assert.deepEqual(seen.filter(Boolean), [[[], 0], [["a"], 1]]);
  assert.equal(h.state.gapProgress, null);
  assert.equal(h.state.gapAnalysis.failures[0].apiNodeId, "b");
});

function fakeDom(h) {
  class FakeNode {
    constructor(tag) { this.tag = tag; this.children = []; }
    append(...items) { this.children.push(...items); }
    addEventListener() {}
    get text() { return this.children.map((child) => child.text ?? child.data).join(""); }
    find(test) { return [this, ...this.children.flatMap((child) => child.find?.(test) || [])].filter(test); }
  }
  h.context.Node = FakeNode;
  h.context.document.createElement = (tag) => new FakeNode(tag);
  h.context.document.createTextNode = (data) => ({ data });
}

const suggestion = {
  apiNodeId: "fn:a", apiLabel: "int a(int fd)", confidence: "low", targetTestFile: null,
  uncoveredReason: [{ claim: "No test calls a().", citations: [
    { refId: "source:1", startLine: 10, endLine: 12 }, { refId: "source:1", startLine: 10, endLine: 12 },
  ] }],
  assertions: ["a() returns 0"],
  candidateGtest: "TEST(A, Calls) {\n  // TODO: confirm the port\n  EXPECT_EQ(0, a(fd));\n}",
  changeStrategy: ["Call a()", "Close fd"], fixturesAndMocks: [],
  setupSteps: [], assumptions: [], risks: [], missingEvidence: ["VSOCK port"],
};

test("a suggestion shows the essentials and the code, and folds the rest into Details", () => {
  const h = harness(() => ({}));
  fakeDom(h);
  const card = h.context.renderGapSuggestion(suggestion, new Map([["source:1", "src/net/a.c"]]));
  const header = card.children[0];
  assert.equal(header.find((item) => item.tag === "h3")[0].text, "a");
  assert.equal(header.find((item) => item.className === "gap-signature")[0].text, "int a(int fd)");
  assert.ok(!card.text.includes("fn:a"));
  assert.ok(!card.find((item) => item.className === "gap-file").length);
  const headings = (element) => element.children.filter((child) => child.tag === "div").map((child) => child.find((item) => item.tag === "h4")[0].text);
  assert.deepEqual(headings(card), ["Why it is currently not covered", "Assertions", "Candidate GoogleTest"]);
  // A single point is a sentence; a citation is the file name and lines.
  const why = card.children.find((child) => child.tag === "div");
  assert.equal(why.children[1].tag, "p");
  const cites = card.find((item) => item.className === "gap-cite");
  assert.deepEqual(cites.map((item) => [item.text, item.title]), [["a.c:10-12", "src/net/a.c:10-12"]]);
  const lines = card.find((item) => item.tag === "pre")[0].children[0].children;
  assert.deepEqual(lines.map((line) => line.className), ["", "gap-todo", "", ""]);
  const toggles = card.children.filter((child) => child.tag === "details");
  assert.deepEqual(toggles.map((child) => child.children[0].text), ["Details"]);
  assert.deepEqual(headings(toggles[0]), ["Change strategy", "Missing evidence"]);
});

test("a suggested test file is shown under the title", () => {
  const h = harness(() => ({}));
  fakeDom(h);
  const card = h.context.renderGapSuggestion({ ...suggestion, targetTestFile: "tests/a_test.cc" });
  assert.equal(card.find((item) => item.className === "gap-file")[0].text, "Add to tests/a_test.cc");
  // A citation whose file is not known is left out.
  assert.equal(card.find((item) => item.className === "gap-cite").length, 0);
});

test("a running analysis is joined and a failed one shows its error", async () => {
  const h = harness((url, options) => {
    if (options.method === "POST") throw Object.assign(new Error("Already running"), { status: 409 });
    return { status: "failed", error: "Model unavailable" };
  });
  await h.context.analyzeSelectedTestGaps();
  assert.equal(h.state.gapError, "Model unavailable");
  assert.equal(h.state.gapAnalysis, null);
  assert.ok(!h.calls.some((call) => call[1] === "/api/runs/run-1/test-gaps" && call[0] === "GET"));
});
