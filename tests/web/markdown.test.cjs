// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");

const source = fs.readFileSync(
  path.join(__dirname, "../../src/codecoverage_agent/web/assets/app.js"),
  "utf8",
);
const start = source.indexOf("function renderMarkdown(");
const end = source.indexOf('elements["intake-form"].addEventListener', start);
assert.ok(start >= 0 && end > start);
assert.doesNotMatch(source, /innerHTML\s*=/);

function element(tag, attributes = {}, ...children) {
  const value = {
    tag,
    attributes,
    children: [],
    open: Boolean(attributes.open),
    listeners: {},
    addEventListener(name, callback) { this.listeners[name] = callback; },
    append(...items) {
      this.children.push(...items.flat().filter((item) => item !== null && item !== undefined));
    },
  };
  value.append(...children);
  return value;
}

const context = vm.createContext({
  document: { createTextNode: (text) => ({ text }) },
  node: element,
  URL,
  window: { location: { origin: "http://localhost" } },
});
vm.runInContext(source.slice(start, end), context);

function descendants(root) {
  return [root, ...(root.children || []).flatMap(descendants)];
}

test("escaped pipes remain in one table cell", () => {
  const result = context.splitTableRow("| API | open\\|close | covered |");
  assert.deepEqual(Array.from(result), ["API", "open\\|close", "covered"]);
});

test("escaped signature punctuation is rendered literally", () => {
  const children = [];
  context.appendInline(
    { append: (child) => children.push(child) },
    "open\\(char\\*\\) not\\_covered Test \\| \\<script\\>",
  );
  assert.equal(
    children.map((child) => child.text).join(""),
    "open(char*) not_covered Test | <script>",
  );
  assert.ok(children.every((child) => !child.tag));
});

test("raw HTML stays text rather than becoming a DOM element", () => {
  const children = [];
  context.appendInline(
    { append: (child) => children.push(child) },
    "<script>alert(1)</script>",
  );
  assert.ok(children.every((child) => !child.tag));
});

test("ordinary emphasis remains supported", () => {
  const children = [];
  context.appendInline(
    { append: (child) => children.push(child) },
    "Safe **Markdown**",
  );
  assert.ok(children.some((child) => child.tag === "strong" && child.children[0] === "Markdown"));
});

test("summary contract renders a hero, metric cards and bounded progress", () => {
  const result = context.renderReportTable([
    ["Metric", "Count", "Rate"],
    ["Target APIs", "20", "100.00%"],
    ["Covered APIs", "14", "70.00%"],
    ["Not-covered APIs", "6", "30.00%"],
    ["Direct coverage", "9", "45.00%"],
    ["Indirect coverage", "5", "25.00%"],
  ]);
  assert.equal(result.tag, "section");
  assert.equal(result.attributes.className, "coverage-dashboard");
  const nodes = descendants(result);
  assert.equal(nodes.filter((item) => item.attributes?.className?.includes("coverage-metric-card")).length, 5);
  assert.ok(nodes.some((item) => item.attributes?.className === "coverage-score" && item.children[0] === "70.00%"));
  assert.ok(nodes.some((item) => item.tag === "progress" && item.attributes.value === 70));
  assert.ok(nodes.every((item) => item.tag !== "script"));
});

test("test metrics render as metric cards", () => {
  const result = context.renderReportTable([
    ["Test metric", "Value"],
    ["Parsed C++ files", "12"],
    ["Discovered test instances", "40"],
    ["BFS test roots", "35"],
  ]);
  assert.equal(result.tag, "section");
  assert.equal(result.attributes.className, "test-metric-grid");
  assert.equal(
    descendants(result).filter((item) => item.attributes?.className === "test-metric-card").length,
    3,
  );
});

test("report display keeps metric cards but omits other tables", () => {
  const markdown = [
    "# API Coverage Report", "", "## Summary", "",
    "| Metric | Count | Rate |", "| --- | ---: | ---: |",
    "| Target APIs | 2 | 100.00% |", "| Covered APIs | 1 | 50.00% |",
    "| Not-covered APIs | 1 | 50.00% |", "| Direct coverage | 1 | 50.00% |",
    "| Indirect coverage | 0 | 0.00% |", "", "## Test Coverage Analysis", "",
    "| Test metric | Value |", "| --- | ---: |", "| Parsed C++ files | 4 |", "",
    "| Test / node ID | Location | APIs in recorded paths | Direct | Indirect | Total |",
    "| --- | --- | --- | ---: | ---: | ---: |",
    "| HiddenTest | hidden.cpp:1 | HiddenApi | 1 | 0 | 1 |", "",
    "| Extra | Details |", "| --- | --- |", "| HiddenRow | HiddenValue |", "",
    "Report note remains visible.",
  ].join("\n");
  const result = context.renderMarkdown(markdown);
  const nodes = descendants(result);
  assert.ok(nodes.some((item) => item.attributes?.className === "coverage-dashboard"));
  assert.ok(nodes.some((item) => item.attributes?.className === "test-metric-grid"));
  assert.ok(nodes.every((item) => item.tag !== "table"));
  const content = JSON.stringify(result);
  assert.doesNotMatch(content, /HiddenTest|hidden\.cpp|HiddenApi|HiddenRow|HiddenValue/);
  assert.match(content, /Report note remains visible/);
});

test("API coverage detail groups every test entry under the exact API without tables", () => {
  const markdown = [
    "## API coverage detail", "", "All test entries.", "",
    "### open(int) — 2 test entries", "", "API node ID: open-int", "",
    "#### Test entry: Same.Name (test-a)", "", "1. **Same.Name** — tests/a.cpp:10",
    "2. **open(int)** — src/api.cpp:20; via calls at tests/a.cpp:12", "",
    "#### Test entry: Same.Name (test-b)", "", "1. **Same.Name** — tests/b.cpp:30",
    "2. **open(int)** — src/api.cpp:20; via calls at tests/b.cpp:32", "",
    "### open(char*) — 1 test entries", "", "API node ID: open-str", "",
    "#### Test entry: Other.Name (test-c)", "", "1. **Other.Name** — tests/c.cpp:40", "",
    "## Following section", "", "Outside the API groups.",
  ].join("\n");
  const rendered = context.renderMarkdown(markdown);
  const groups = descendants(rendered).filter((item) => item.tag === "details");
  assert.equal(groups.length, 2);
  assert.equal(groups[0].children[0].tag, "summary");
  assert.equal(descendants(groups[0]).filter((item) => item.tag === "h4").length, 0);
  groups[0].open = true;
  groups[0].listeners.toggle();
  assert.equal(descendants(groups[0]).filter((item) => item.tag === "h4").length, 2);
  assert.match(JSON.stringify(groups[0]), /test-a/);
  assert.match(JSON.stringify(groups[0]), /test-b/);
  assert.doesNotMatch(JSON.stringify(groups[0]), /test-c/);
  groups[0].listeners.toggle();
  assert.equal(descendants(groups[0]).filter((item) => item.tag === "h4").length, 2);
  groups[1].open = true;
  groups[1].listeners.toggle();
  assert.doesNotMatch(JSON.stringify(groups[1]), /Outside the API groups/);
  assert.ok(descendants(rendered).every((item) => item.tag !== "table"));
});

test("API detail expansion survives rerenders and keeps same-named APIs separate", () => {
  const markdown = "## API coverage detail\n\n### open() — 1 test entries\n\nAPI node ID: one\n\n#### Test entry: A\n\n### open() — 1 test entries\n\nAPI node ID: two\n\n#### Test entry: B";
  const expandedApiIds = new Set();
  let result = context.renderMarkdown(markdown, { expandedApiIds });
  const first = descendants(result).filter((item) => item.tag === "details")[0];
  first.open = true;
  first.listeners.toggle();
  result = context.renderMarkdown(markdown, { expandedApiIds });
  const groups = descendants(result).filter((item) => item.tag === "details");
  assert.equal(groups[0].open, true);
  assert.equal(groups[1].open, false);
  assert.equal(descendants(groups[0]).filter((item) => item.tag === "h4").length, 1);
  groups[0].open = false;
  groups[0].listeners.toggle();
  assert.equal(expandedApiIds.size, 0);
});
