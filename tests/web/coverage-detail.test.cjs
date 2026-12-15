// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");

const source = fs.readFileSync(path.join(__dirname, "../../src/codecoverage_agent/web/assets/app.js"), "utf8");
const start = source.indexOf("function renderMarkdown(");
const end = source.indexOf('elements["intake-form"].addEventListener', start);
const context = vm.createContext({});
vm.runInContext(source.slice(start, end), context);

function entry(id, label, file, line) {
  return { test_node_id: id, relation: "indirect", call_chain: [
    { node_id: id, label, file_path: file, start_line: line },
    { node_id: "helper", label: "Helper", file_path: "src/helper.cpp", start_line: 10 },
    { node_id: "target", label: "open", file_path: "src/api.cpp", start_line: 20 },
  ] };
}

const report = { test_entry_paths_complete: true, classifications: [
  { api_node_id: "open-int", api_name: "open(int)", coverage: "covered", test_entry_paths: [
    entry("test-a", "Same.Name", "tests/a.cpp", 11), entry("test-b", "Same.Name", "tests/b.cpp", 22),
  ] },
  { api_node_id: "open-str", api_name: "open(char*)", coverage: "covered", test_entry_paths: [
    entry("test-c", "Other.Name", "tests/c.cpp", 33),
  ] },
  { api_node_id: "missing", api_name: "Uncovered", coverage: "not_covered" },
] };

test("keeps overloaded APIs and same-named test identities distinct", () => {
  const apis = context.coverageDetailModel(report);
  assert.equal(apis.length, 2);
  const integer = apis.find((api) => api.id === "open-int");
  assert.deepEqual(Array.from(integer.entries, (entry) => entry.test_node_id), ["test-a", "test-b"]);
  assert.equal(integer.entries[0].chain, report.classifications[0].test_entry_paths[0].call_chain);
  assert.equal(integer.entries[0].relation, "indirect");
});

test("searches all entries, including entries not on the initial page", () => {
  const large = structuredClone(report);
  large.classifications[0].test_entry_paths = Array.from({ length: 65 }, (_, i) =>
    entry(`test-${i}`, `Fixture.Case${String(i).padStart(2, "0")}`, "tests/late.cpp", 100 + i));
  const model = context.coverageDetailModel(large);
  const result = context.filterCoverageDetails(model, "CASE64");
  assert.equal(result.length, 1);
  assert.equal(result[0].entries.length, 1);
  assert.equal(result[0].entries[0].test_node_id, "test-64");
  assert.equal(model.find((api) => api.id === "open-int").entries.length, 65);
});

test("supports API plus test search and disambiguates locations", () => {
  const model = context.coverageDetailModel(report);
  const result = context.filterCoverageDetails(model, "open(int) b.cpp");
  assert.equal(result[0].entries[0].test_node_id, "test-b");
  assert.equal(result[0].entries.length, 1);
  assert.equal(context.filterCoverageDetails(model, "no-such-test").length, 0);
  assert.equal(context.filterCoverageDetails(model, "   "), model);
});

test("counts every entry when coverage.json keeps only the shortest", () => {
  const capped = structuredClone(report);
  capped.classifications[0].test_entry_count = 40;
  const model = context.coverageDetailModel(capped);
  const integer = model.find((api) => api.id === "open-int");
  assert.equal(integer.count, 40);
  assert.equal(integer.entries.length, 2);
  assert.equal(model.find((api) => api.id === "open-str").count, 1);
  assert.equal(context.filterCoverageDetails(model, "a.cpp")[0].count, 1);
});
