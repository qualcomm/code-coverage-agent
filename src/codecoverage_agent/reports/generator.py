# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Deterministic concise projection of a completed coverage artifact."""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import PurePosixPath

from ..codegraph import is_under_paths
from ..plan import AnalysisPlan
from ..security import redact_log_text

TEMPLATE_VERSION = "markdown/1.5"

# Leaves room under the 10 MiB report limit for the summary and the test table.
MAX_DETAIL_BYTES = 8 * 1024 * 1024

TEST_METRICS = (
    ("parsedCppFiles", "Parsed C++ files"),
    ("testInstances", "Discovered test instances"),
    ("bfsRootTestInstances", "BFS test roots"),
    ("bfsVisitedNodes", "BFS visited nodes"),
)


def _text(value: object, root: str) -> str:
    """Escape Markdown syntax and redact the build root and known credential forms."""
    text = "Not provided" if value is None else str(value)
    text = redact_log_text(text).replace("\\", "/")
    text = text.replace(root.rstrip("/"), "[build]")
    text = " ".join(text.split())
    return re.sub(r"([\\`*_{}\[\]<>()#+.!|])", r"\\\1", text)


def _path(value: object, root: str) -> str:
    if not value:
        return "Not provided"
    path = str(value).replace("\\", "/")
    prefix = root.rstrip("/") + "/"
    if path.startswith(prefix):
        path = path[len(prefix) :]
    elif PurePosixPath(path).is_absolute() or re.match(r"^[A-Za-z]:/", path):
        return "[external path omitted]"
    if ".." in PurePosixPath(path).parts:
        return "[external path omitted]"
    return _text(path, root)


def _percentage(value: int, total: int) -> str:
    return f"{value * 100 / total:.2f}%" if total else "N/A"


def _valid_test_root(first: dict, plan: AnalysisPlan) -> bool:
    if first.get("kind") == "gtest_instance":
        return True
    # Generic roots retain their graph kind. Attribute them only inside the
    # frozen test selection; no graph or current source is read by reporting.
    if first.get("kind") not in {"function", "method", "file"}:
        return False
    path = first.get("file_path")
    if not isinstance(path, str) or not path:
        return False
    path = path.replace("\\", "/")
    prefix = str(plan.project_root).replace("\\", "/").rstrip("/") + "/"
    if path.startswith(prefix):
        path = path[len(prefix) :]
    if PurePosixPath(path).is_absolute() or re.match(r"^[A-Za-z]:/", path):
        return False
    if ".." in PurePosixPath(path).parts:
        return False
    return is_under_paths(path, plan.test_paths)


def _valid_test_path(item: dict, plan: AnalysisPlan) -> bool:
    chain = item.get("call_chain", [])
    if not chain:
        return False
    first = chain[0]
    return (
        _valid_test_root(first, plan)
        and isinstance(first.get("node_id"), str)
        and bool(first["node_id"].strip())
        and isinstance(first.get("label"), str)
        and bool(first["label"].strip())
        and chain[-1].get("node_id") == item["api_node_id"]
        and all(
            isinstance(step.get("node_id"), str)
            and bool(step["node_id"].strip())
            and isinstance(step.get("label"), str)
            and bool(step["label"].strip())
            for step in chain
        )
    )


def _test_analysis(
    summary: dict, items: list[dict], targets: dict, plan: AnalysisPlan
) -> list[str]:
    """Summarize recorded representative paths without claiming a full matrix."""
    root = str(plan.project_root).replace("\\", "/")
    groups: dict[str, dict] = {}
    attributable = 0
    unattributable = 0
    for item in items:
        if item["coverage"] != "covered":
            continue
        if not _valid_test_path(item, plan):
            unattributable += 1
            continue
        chain = item["call_chain"]
        first = chain[0]
        test_id = first["node_id"]
        target = targets[item["api_node_id"]]
        group = groups.setdefault(
            test_id,
            {
                "label": first["label"],
                "identity": (f"{_text(first['label'], root)} ({_text(test_id, root)})"),
                "location": (
                    f"{_path(first.get('file_path'), root)}:{_text(first.get('start_line'), root)}"
                ),
                "apis": {},
            },
        )
        group["apis"][target.node_id] = {
            "identity": (f"{_text(target.label, root)} ({_text(target.node_id, root)})"),
            "relation": item.get("relation"),
        }
        attributable += 1

    lines = [
        "",
        "## Test Coverage Analysis",
        "",
        "| Test metric | Value |",
        "| --- | ---: |",
    ]
    for key, label in TEST_METRICS:
        value = summary.get(key)
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError(f"Invalid test analysis metric: {key}")
        lines.append(f"| {label} | {_text(value, root)} |")
    lines.extend(
        [
            f"| Tests represented in recorded API paths | {len(groups)} |",
            f"| Covered APIs with attributable test evidence | {attributable} |",
            f"| Covered APIs without attributable test evidence | {unattributable} |",
            "",
            "| Test / node ID | Location | APIs in recorded paths | Direct | Indirect | Total |",
            "| --- | --- | --- | ---: | ---: | ---: |",
        ]
    )
    for test_id in sorted(groups, key=lambda key: (groups[key]["label"], key)):
        group = groups[test_id]
        apis = group["apis"]
        ordered_ids = sorted(apis, key=lambda key: (targets[key].label, key))
        direct = sum(apis[key]["relation"] == "direct" for key in ordered_ids)
        indirect = sum(apis[key]["relation"] == "indirect" for key in ordered_ids)
        lines.append(
            f"| {group['identity']} | {group['location']} | "
            f"{'; '.join(apis[key]['identity'] for key in ordered_ids)} | "
            f"{direct} | {indirect} | {len(apis)} |"
        )
    if not groups:
        lines.append("| No attributable test evidence | Not provided | Not provided | 0 | 0 | 0 |")
    lines.extend(
        [
            "",
            "> These statistics summarize representative API paths. API coverage detail "
            "lists the individual test entries when available. Static reachability does "
            "not establish test execution, pass rates or assertion quality.",
            "",
        ]
    )
    return lines


def _location(step: dict, root: str, line_key: str = "start_line") -> str:
    return f"{_path(step.get('file_path'), root)}:{_text(step.get(line_key) or None, root)}"


def _valid_entry(entry: object, item: dict, plan: AnalysisPlan) -> bool:
    if not isinstance(entry, dict) or entry.get("relation") not in ("direct", "indirect"):
        return False
    chain = entry.get("call_chain")
    if (
        not isinstance(chain, list)
        or not all(isinstance(step, dict) for step in chain)
        or not _valid_test_path({"call_chain": chain, "api_node_id": item["api_node_id"]}, plan)
        or len(chain) - 1 > plan.max_depth
        or entry.get("test_node_id") != chain[0]["node_id"]
        # A shortest path cannot contain a cycle.
        or len({step["node_id"] for step in chain}) != len(chain)
    ):
        return False
    for index, step in enumerate(chain):
        if not isinstance(step.get("kind"), str) or not step["kind"].strip():
            return False
        if step.get("file_path") is not None and not isinstance(step["file_path"], str):
            return False
        line = step.get("start_line")
        if line is not None and (type(line) is not int or line < 0):
            return False
        incoming = step.get("incoming_edge")
        if index == 0:
            if incoming is not None:
                return False
            continue
        if (
            not isinstance(incoming, dict)
            or not isinstance(incoming.get("kind"), str)
            or not incoming["kind"].strip()
        ):
            return False
        for key in ("line", "column"):
            value = incoming.get(key)
            if value is not None and (type(value) is not int or value < 0):
                return False
        for key in ("phase", "buildActivity"):
            if incoming.get(key) is not None and not isinstance(incoming[key], str):
                return False
    return True


def _entry_paths(item: dict, plan: AnalysisPlan) -> tuple[list[dict], int, int]:
    """Return the usable recorded entries, how many were skipped, and the total count.

    The artifact as a whole must be consistent; a malformed or duplicate entry is
    skipped and counted, as an unattributable representative path is.
    """
    entries = item.get("test_entry_paths")
    if not isinstance(entries, list):
        raise ValueError("Complete test entry evidence requires an entry list for every API")
    total = item.get("test_entry_count", len(entries))
    if type(total) is not int or total < len(entries):
        raise ValueError("Invalid test entry count")
    if item["coverage"] != "covered":
        if entries or total:
            raise ValueError("Not-covered API cannot have test entry paths")
        return [], 0, 0
    if not entries:
        raise ValueError("Covered API is missing its complete test entry paths")
    valid: list[dict] = []
    seen: set[str] = set()
    for entry in entries:
        if _valid_entry(entry, item, plan) and entry["test_node_id"] not in seen:
            seen.add(entry["test_node_id"])
            valid.append(entry)
    valid.sort(key=lambda entry: (entry["call_chain"][0]["label"], entry["test_node_id"]))
    return valid, len(entries) - len(valid), total


def _entry_lines(entry: dict, node_id: str, targets: dict, root: str) -> list[str]:
    chain = entry["call_chain"]
    first = chain[0]
    lines = [
        f"#### Test entry: {_text(first['label'], root)} ({_text(entry['test_node_id'], root)})",
        "",
        f"Entry location: {_location(first, root)}. Coverage from this entry: {entry['relation']}.",
        "",
    ]
    for index, step in enumerate(chain):
        label = targets[node_id].label if index == len(chain) - 1 else step["label"]
        line = f"{index + 1}. **{_text(label, root)}** — {_location(step, root)}"
        if index:
            incoming = step["incoming_edge"]
            location = {
                "file_path": chain[index - 1].get("file_path"),
                "line": incoming.get("line"),
            }
            line += f"; via {_text(incoming['kind'], root)}"
            if incoming.get("phase"):
                line += f" ({_text(incoming['phase'], root)})"
            line += f" at {_location(location, root, 'line')}"
            if incoming.get("buildActivity") not in {
                None,
                "active_or_not_build_conditioned",
            }:
                line += f"; build activity: {_text(incoming['buildActivity'], root)}"
        lines.append(line)
    lines.append("")
    return lines


def _size(lines: list[str]) -> int:
    return sum(len(line.encode("utf-8")) + 1 for line in lines)


def _api_coverage_detail(
    report: dict, items: list[dict], targets: dict, plan: AnalysisPlan
) -> list[str]:
    root = str(plan.project_root).replace("\\", "/")
    complete = report.get("test_entry_paths_complete", False)
    if type(complete) is not bool:
        raise ValueError("Invalid test entry completeness marker")
    entries_by_api = (
        {item["api_node_id"]: _entry_paths(item, plan) for item in items} if complete else {}
    )
    covered = [item for item in items if item["coverage"] == "covered"]
    lines = ["", "## API coverage detail", ""]
    if not covered:
        return [*lines, "No covered APIs were recorded.", ""]
    if complete:
        lines.extend(
            [
                "Each covered API lists the test entries that reach it, with one shortest "
                f"static path per entry (maximum {plan.max_depth} edges). Its heading counts "
                "every entry; when more tests reach it than the analysis records, the ones "
                "with the shortest paths are listed. Source locations identify node "
                "definitions; incoming edges identify recorded call sites or test-framework "
                "transitions.",
                "",
            ]
        )
    else:
        lines.extend(
            [
                "> All test entries were not recorded in this older analysis. "
                "Run a new coverage analysis to populate this section. "
                "The existing covered classifications are preserved.",
                "",
            ]
        )
    budget = MAX_DETAIL_BYTES
    omitted = 0
    for item in covered:
        node_id = item["api_node_id"]
        recorded = entries_by_api.get(node_id)
        if recorded is None:
            lines.extend(
                [
                    f"### {_text(targets[node_id].label, root)} — entries not provided",
                    "",
                    f"API node ID: {_text(node_id, root)}",
                    "",
                    "Test entries: Not provided in this analysis.",
                    "",
                ]
            )
            continue
        entries, skipped, total = recorded
        count = f"{total} test entries"
        if len(entries) + skipped < total:
            count += f", the {len(entries) + skipped} shortest listed"
        heading = [
            f"### {_text(targets[node_id].label, root)} — {count}",
            "",
            f"API node ID: {_text(node_id, root)}",
            "",
        ]
        if skipped:
            heading.extend([f"Skipped entries with invalid evidence: {skipped}.", ""])
        block = [line for entry in entries for line in _entry_lines(entry, node_id, targets, root)]
        if _size(heading) + _size(block) > budget:
            # Keep every heading and count; drop paths rather than fail the report.
            omitted += 1
            block = []
        budget -= _size(heading) + _size(block)
        lines.extend([*heading, *block])
    if omitted:
        lines.extend(
            [
                f"> Paths are omitted for {omitted} of {len(covered)} covered APIs to keep this "
                "report within its size limit; coverage.json records them.",
                "",
            ]
        )
    return lines


def generate_markdown(*, run_id: str, plan: AnalysisPlan, coverage: bytes) -> str:
    """Render fixed artifact bytes; never inspect current source or rerun analysis."""
    del run_id  # The concise report intentionally contains no metadata section.
    plan.verify_integrity()
    report = json.loads(coverage)
    if not isinstance(report, dict) or report.get("schema_version") != "coverage/1.0":
        raise ValueError("Unsupported coverage schema")
    expected = {
        "plan_id": plan.plan_id,
        "plan_hash": plan.confirmation.plan_hash,
        "snapshot_id": plan.graph.snapshot_id,
    }
    if any(report.get(key) != value for key, value in expected.items()):
        raise ValueError("Coverage lineage does not match the Frozen Plan")
    for key in ("generated_at", "analyzer_version", "summary", "classifications"):
        if key not in report:
            raise ValueError("Coverage artifact is missing required report fields")

    items = report["classifications"]
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ValueError("Invalid coverage classifications")
    targets = {target.node_id: target for target in plan.api_targets}
    ids = [item.get("api_node_id") for item in items]
    if any(not isinstance(identity, str) for identity in ids):
        raise ValueError("Every report API requires its frozen node identity")
    if len(ids) != len(set(ids)) or set(ids) != set(targets):
        raise ValueError("Coverage classifications do not match the frozen denominator")

    for item in items:
        if item.get("coverage") not in {"covered", "not_covered"}:
            raise ValueError("Unsupported coverage classification")
        if item.get("relation") not in {None, "direct", "indirect"}:
            raise ValueError("Unsupported coverage relation")
        if item["coverage"] == "not_covered" and item.get("relation"):
            raise ValueError("Not-covered API cannot have a coverage relation")
        wrapper_status = item.get("wrapper_status")
        if wrapper_status not in {
            None,
            "equivalent",
            "not_equivalent",
            "unknown",
            "agent_error",
            "decision_rejected",
            "not_evaluated",
        }:
            raise ValueError("Unsupported wrapper status")
        if item["coverage"] == "covered" and wrapper_status is not None:
            raise ValueError("Wrapper status is only valid within not-covered APIs")
        if not isinstance(item.get("wrapper_results", []), list):
            raise ValueError("Invalid wrapper results")
        if not isinstance(item.get("call_chain", []), list) or not all(
            isinstance(step, dict) for step in item.get("call_chain", [])
        ):
            raise ValueError("Invalid coverage call chain")

    counts = Counter(item["coverage"] for item in items)
    relations = Counter(item["relation"] for item in items if item.get("relation"))
    wrappers = Counter(item["wrapper_status"] for item in items if item.get("wrapper_status"))
    summary = report["summary"]
    if (
        not isinstance(summary, dict)
        or type(summary.get("targetApiCount")) is not int
        or summary["targetApiCount"] != len(targets)
    ):
        raise ValueError("Coverage summary denominator is inconsistent")
    for key, expected_counts in (
        ("coverageCategories", counts),
        ("pathRelations", relations),
        ("wrapperStatusesWithinNotCovered", wrappers),
    ):
        values = summary.get(key)
        if not isinstance(values, dict) or any(
            type(value) is not int or value < 0 for value in values.values()
        ):
            raise ValueError("Invalid coverage summary counts")
        if Counter(values) != expected_counts:
            raise ValueError("Coverage summary does not match classifications")

    total = len(targets)
    lines = [
        "# API Coverage Report",
        "",
        "> Static API reachability only; this is not runtime line/branch coverage "
        "and does not prove test execution or assertion quality.",
        "",
        "## Summary",
        "",
        "| Metric | Count | Rate |",
        "| --- | ---: | ---: |",
        f"| Target APIs | {total} | {_percentage(total, total)} |",
        (f"| Covered APIs | {counts['covered']} | {_percentage(counts['covered'], total)} |"),
        (
            f"| Not-covered APIs | {counts['not_covered']} | "
            f"{_percentage(counts['not_covered'], total)} |"
        ),
        (
            f"| Direct coverage | {relations['direct']} | "
            f"{_percentage(relations['direct'], total)} |"
        ),
        (
            f"| Indirect coverage | {relations['indirect']} | "
            f"{_percentage(relations['indirect'], total)} |"
        ),
    ]
    ordered = sorted(
        items,
        key=lambda item: (
            targets[item["api_node_id"]].label,
            item["api_node_id"],
        ),
    )
    lines.extend(_test_analysis(summary, ordered, targets, plan))
    lines.extend(_api_coverage_detail(report, ordered, targets, plan))
    return "\n".join(lines)
