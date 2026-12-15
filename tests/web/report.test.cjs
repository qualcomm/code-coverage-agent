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

function descendants(value) {
  return [value, ...(value?.children || []).flatMap(descendants)];
}

function element(tag, attributes = {}, ...children) {
  const value = {
    tag, ...attributes, children: [],
    append(...items) { this.children.push(...items.flat().filter((item) => item != null)); },
    replaceChildren(...items) { this.children = []; this.append(...items); },
    querySelector(selector) {
      return descendants(this).find((item) => item?.className?.split(" ").includes(selector.slice(1))) || null;
    },
    reset() {},
  };
  value.append(...children);
  return value;
}

function harness(respond) {
  const elements = {};
  const calls = [];
  const timers = new Map();
  let timerId = 0;
  const context = vm.createContext({
    document: { getElementById: (id) => elements[id] ||= element("div") },
    setTimeout: (callback) => { timers.set(++timerId, callback); return timerId; },
    clearTimeout: (id) => timers.delete(id),
    clearInterval() {},
    URL,
  });
  vm.runInContext(source.slice(0, end), context);
  context.node = element;
  context.api = async (url, options = {}) => {
    calls.push([options.method || "GET", url]);
    return respond(url, options);
  };
  for (const name of ["renderAccount", "renderModelConnection", "renderAgent", "setBusy", "restorePathPreferences", "resetActivityClock"]) {
    context[name] = () => {};
  }
  context.intakePresentation = () => ({ scopeReady: true });
  context.canEditSelection = () => true;
  context.renderMarkdown = (text, options) => element("article", { className: "markdown-report", ...options }, text);
  const state = vm.runInContext("state", context);
  state.session = { modelConnection: { connected: true } };
  return { context, state, calls, elements, timers };
}

function analysis(runId = "run-1", status = "completed") {
  return { run_id: runId, status, report: { classifications: [
    { api_node_id: "covered", api_name: "Covered API", coverage: "covered" },
    { api_node_id: "gap", api_name: "Uncovered API", coverage: "not_covered" },
  ] } };
}

function report(status = "completed", runId = "run-1") {
  return { report_id: `report-${runId}`, run_id: runId, status };
}

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

async function settle(h) {
  for (let i = 0; i < 30 && h.state.reportGenerating; i++) {
    await new Promise((resolve) => setImmediate(resolve));
  }
  assert.equal(h.state.reportGenerating, false, "report request did not settle");
}

test("analysis completion generates a report once, hides its tables and keeps the API analysis table", async () => {
  const h = harness((url) => {
    if (url.endsWith("/analysis")) return analysis();
    if (url.endsWith("/report")) return report("pending");
    if (url.endsWith("/generate")) return report();
    if (url.endsWith("/content")) return "# Automatic report";
    assert.fail(url);
  });
  h.state.intake = { run_id: "run-1", state: "CONFIRMED" };
  h.state.session.modelConnection.connected = false;
  h.state.analysis = analysis("run-1", "analyzing");
  h.context.render();
  assert.equal(h.calls.length, 0);
  await h.context.pollAnalysis();
  await settle(h);
  h.context.render();
  h.context.render();
  assert.deepEqual(h.calls, [
    ["GET", "/api/runs/run-1/analysis"],
    ["POST", "/api/runs/run-1/report"],
    ["POST", "/api/reports/report-run-1/generate"],
    ["GET", "/api/reports/report-run-1/content"],
  ]);
  assert.equal(h.state.markdown, "# Automatic report");
  const nodes = descendants(h.elements["report-body"]);
  assert.ok(nodes.some((item) => item?.className === "markdown-report"));
  assert.equal(nodes.filter((item) => item?.tag === "table" && item.className === "coverage-table").length, 1);
  assert.ok(nodes.some((item) => item?.className === "analysis-result"));
  assert.ok(!nodes.some((item) => item?.dataset?.action === "generate-report"));
  assert.deepEqual(nodes.filter((item) => item?.dataset?.gapApiId).map((item) => item.dataset.gapApiId), ["gap"]);
});

test("an immediately completed confirmation also generates its report", async () => {
  const h = harness((url) => {
    if (url.endsWith("/confirm")) return { intake: { session_id: "intake-1", run_id: "run-1", state: "CONFIRMED" }, analysis: analysis() };
    if (url.endsWith("/report")) return report();
    if (url.endsWith("/content")) return "# Confirmed report";
    assert.fail(url);
  });
  h.state.intake = { session_id: "intake-1", revision: 1 };
  await h.context.confirmPlan();
  await settle(h);
  assert.equal(h.state.markdown, "# Confirmed report");
  assert.equal(h.calls.filter((call) => call[1].endsWith("/report")).length, 1);
});

test("completed reports are reused and in-flight requests are not duplicated", async () => {
  const pending = deferred();
  const h = harness((url) => url.endsWith("/report") ? pending.promise : "# Saved report");
  h.state.analysis = analysis();
  h.context.render();
  h.context.render();
  assert.equal(h.calls.length, 1);
  pending.resolve(report());
  await settle(h);
  assert.equal(h.state.markdown, "# Saved report");
  assert.ok(!h.calls.some((call) => call[1].endsWith("/generate")));
});

test("a report running in another browser is polled and then displayed", async () => {
  const h = harness((url) => {
    if (url.endsWith("/report")) return report("running");
    if (url.endsWith("/content")) return "# Finished report";
    return report();
  });
  h.state.analysis = analysis();
  h.context.render();
  await settle(h);
  assert.equal(h.timers.size, 1);
  await h.context.pollReport();
  assert.equal(h.state.markdown, "# Finished report");
  assert.ok(!h.calls.some((call) => call[1].endsWith("/generate")));
});

test("a concurrent generation claim is recovered by reading report status", async () => {
  const h = harness((url) => {
    if (url.endsWith("/report")) return report("pending");
    if (url.endsWith("/generate")) throw Object.assign(new Error("Already claimed"), { status: 409 });
    if (url.endsWith("/content")) return "# Concurrent report";
    return report();
  });
  h.state.analysis = analysis();
  h.context.render();
  await settle(h);
  assert.equal(h.state.reportError, null);
  assert.equal(h.state.markdown, "# Concurrent report");
});

test("failed generation stops automatic attempts and a manual retry executes the producer", async () => {
  let generated = 0;
  const h = harness((url) => {
    if (url.endsWith("/report")) return report(generated ? "failed" : "pending");
    if (url.endsWith("/retry")) return report("pending");
    if (url.endsWith("/generate")) return report(++generated === 1 ? "failed" : "completed");
    if (url.endsWith("/content")) return "# Retried report";
    assert.fail(url);
  });
  h.state.analysis = analysis();
  h.context.render();
  await settle(h);
  h.context.render();
  assert.equal(generated, 1);
  assert.ok(descendants(h.elements["report-body"]).some((item) => item?.dataset?.action === "retry-report"));
  await h.context.retryReport();
  assert.equal(generated, 2);
  assert.equal(h.state.markdown, "# Retried report");
});

test("request failures remain visible and can be retried before a report exists", async () => {
  let failed = false;
  const h = harness((url) => {
    if (!failed) { failed = true; throw new Error("Connection interrupted"); }
    return url.endsWith("/report") ? report() : "# Recovered report";
  });
  h.state.analysis = analysis();
  h.context.render();
  await settle(h);
  h.context.render();
  assert.equal(h.calls.length, 1);
  assert.equal(h.state.reportError, "Connection interrupted");
  await h.context.retryReport();
  assert.equal(h.state.reportError, null);
  assert.equal(h.state.markdown, "# Recovered report");
});

test("switching analyses discards old requests without unlocking a new request", async () => {
  const oldRequest = deferred();
  const newRequest = deferred();
  const h = harness((url) => {
    if (url === "/api/runs/run-1/report") return oldRequest.promise;
    if (url === "/api/runs/run-2/report") return newRequest.promise;
    if (url.endsWith("/content")) return "# New report";
    assert.fail(url);
  });
  h.state.analysis = analysis();
  h.context.render();
  h.context.resetAnalysis();
  h.state.analysis = analysis("run-2");
  h.context.render();
  oldRequest.resolve(report("pending"));
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(h.state.reportGenerating, true);
  assert.equal(h.calls.length, 2);
  newRequest.resolve(report("completed", "run-2"));
  await settle(h);
  assert.equal(h.state.markdown, "# New report");
});

test("stale Markdown and poll responses cannot replace a new analysis", async () => {
  for (const delayedStage of ["content", "poll"]) {
    const stale = deferred();
    const h = harness((url) => {
      if (url === "/api/runs/run-1/report") return report(delayedStage === "poll" ? "running" : "completed");
      if (url === "/api/reports/report-run-1/content" || url === "/api/reports/report-run-1") return stale.promise;
      if (url === "/api/runs/run-2/report") return report("completed", "run-2");
      if (url === "/api/reports/report-run-2/content") return "# Current report";
      assert.fail(url);
    });
    h.state.analysis = analysis();
    h.context.render();
    await new Promise((resolve) => setImmediate(resolve));
    const poll = delayedStage === "poll" ? h.context.pollReport() : Promise.resolve();
    h.context.resetAnalysis();
    h.state.analysis = analysis("run-2");
    h.context.render();
    await settle(h);
    stale.resolve(delayedStage === "poll" ? report() : "# Stale report");
    await poll;
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(h.state.report.run_id, "run-2");
    assert.equal(h.state.markdown, "# Current report");
  }
});

test("poll and Markdown download failures offer retry without an automatic loop", async () => {
  for (const failedStage of ["content", "poll"]) {
    const h = harness((url) => {
      if (url.endsWith("/report")) return report(failedStage === "poll" ? "running" : "completed");
      throw new Error("Read failed");
    });
    h.state.analysis = analysis();
    h.context.render();
    await settle(h);
    if (failedStage === "poll") await h.context.pollReport();
    const count = h.calls.length;
    h.context.render();
    assert.equal(h.calls.length, count);
    assert.equal(h.state.reportError, "Read failed");
    assert.ok(descendants(h.elements["report-body"]).some((item) => item?.dataset?.action === "retry-report"));
  }
});
