# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import copy
import json
from typing import Any

from codecoverage_agent.coverage.engine.evidence import canonical_json, hash_object, sha256_text

EQUIVALENT_CATEGORIES = {
    "target_call",
    "parameter_mapping",
    "constant",
    "return_behavior",
    "side_effect",
    "build_condition",
}
DECISIONS = {"equivalent", "not_equivalent", "insufficient_evidence"}
VALIDATOR_VERSION = "python-wrapper-validator/0.2.0"


def build_agent_request(bundle: dict[str, Any]) -> dict[str, Any]:
    if hash_object(bundle, "evidenceBundleHash") != bundle.get("evidenceBundleHash"):
        raise ValueError("evidence bundle hash mismatch")
    context = bundle.get("agentContext") or {}
    if hash_object(context, "agentContextHash") != context.get("agentContextHash"):
        raise ValueError("agent context hash mismatch")
    allowed = bundle.get("allowedEvidenceRefs") or []
    slices = [item for item in bundle.get("sourceSlices", []) if item.get("refId") in allowed]
    if len(allowed) < 2 or len(set(allowed)) != len(allowed) or len(slices) != len(allowed):
        raise ValueError("at least two unique approved source slices are required")
    primary = [item for item in slices if item.get("role") in {"candidate", "comparator"}]
    if sorted(item.get("role") for item in primary) != ["candidate", "comparator"]:
        raise ValueError("one candidate and one comparator source slice are required")
    if (
        next(item for item in primary if item["role"] == "candidate")["nodeId"]
        != bundle["candidateApiNodeId"]
    ):
        raise ValueError("candidate source identity mismatch")
    if (
        next(item for item in primary if item["role"] == "comparator")["nodeId"]
        != bundle["comparatorApiNodeId"]
    ):
        raise ValueError("comparator source identity mismatch")
    for item in slices:
        if sha256_text(item["content"]) != item.get("contentHash"):
            raise ValueError(f"source content hash mismatch: {item.get('refId')}")
    request = {
        "schemaVersion": "wrapper-agent-request/1.0",
        "taskType": "wrapper_equivalence",
        "candidateApiNodeId": bundle["candidateApiNodeId"],
        "comparatorApiNodeId": bundle["comparatorApiNodeId"],
        "sharedTargetNodeId": bundle["sharedTargetNodeId"],
        "evidenceBundleHash": bundle["evidenceBundleHash"],
        "agentContextHash": context["agentContextHash"],
        "buildContext": copy.deepcopy(bundle.get("buildContext", {})),
        "relation": copy.deepcopy(bundle.get("candidateRelation", {})),
        "factIndex": copy.deepcopy(context),
        "approvedSourceEvidence": sorted(slices, key=lambda item: (item["role"], item["refId"])),
        "allowedEvidenceRefs": sorted(allowed),
    }
    request["requestHash"] = hash_object(request)
    return request


def bind_decision(raw: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    return {
        "schemaVersion": "wrapper-equivalence-decision/1.0",
        "candidateApiNodeId": request["candidateApiNodeId"],
        "comparatorApiNodeId": request["comparatorApiNodeId"],
        "sharedTargetNodeId": request["sharedTargetNodeId"],
        "requestHash": request["requestHash"],
        "decision": raw.get("decision"),
        "witness": raw.get("witness", []),
        "evidenceRefs": raw.get("evidenceRefs", []),
        "missingEvidence": raw.get("missingEvidence", []),
        "evidenceBundleHash": request["evidenceBundleHash"],
        "agentContextHash": request["agentContextHash"],
    }


def validate_decision(request: dict[str, Any], decision: dict[str, Any]) -> dict[str, Any]:
    errors: list[dict[str, str]] = []

    def error(code: str, path: str, message: str) -> None:
        errors.append({"code": code, "path": path, "message": message})

    if decision.get("decision") not in DECISIONS:
        error("decision_schema_invalid", "/decision", "Decision is not allowed.")
    for key in (
        "candidateApiNodeId",
        "comparatorApiNodeId",
        "sharedTargetNodeId",
        "requestHash",
        "evidenceBundleHash",
        "agentContextHash",
    ):
        if decision.get(key) != request.get(key):
            error("identity_mismatch", f"/{key}", f"{key} does not match request.")
    witness = decision.get("witness")
    missing = decision.get("missingEvidence")
    refs = decision.get("evidenceRefs")
    if not isinstance(witness, list):
        error("decision_schema_invalid", "/witness", "Witness must be an array.")
        witness = []
    if not isinstance(missing, list):
        error("decision_schema_invalid", "/missingEvidence", "Missing evidence must be an array.")
        missing = []
    if not isinstance(refs, list) or len(refs) != len(set(refs)):
        error("decision_schema_invalid", "/evidenceRefs", "Evidence refs must be unique.")
        refs = []
    source_by_ref = {item["refId"]: item for item in request["approvedSourceEvidence"]}
    primary_refs = {
        item["refId"]
        for item in request["approvedSourceEvidence"]
        if item.get("role") in {"candidate", "comparator"}
    }
    cited_refs: set[str] = set()
    for claim_index, claim in enumerate(witness):
        if not isinstance(claim, dict) or not claim.get("category") or not claim.get("claim"):
            error(
                "decision_schema_invalid", f"/witness/{claim_index}", "Witness claim is malformed."
            )
            continue
        citations = claim.get("citations")
        if not isinstance(citations, list) or not citations:
            error(
                "decision_schema_invalid",
                f"/witness/{claim_index}/citations",
                "Citations are required.",
            )
            continue
        for citation_index, citation in enumerate(citations):
            source = (
                source_by_ref.get(citation.get("refId")) if isinstance(citation, dict) else None
            )
            if not source:
                error(
                    "evidence_ref_not_allowed",
                    f"/witness/{claim_index}/citations/{citation_index}",
                    "Citation is outside approved evidence.",
                )
                continue
            cited_refs.add(citation["refId"])
            if not isinstance(citation.get("startLine"), int) or not isinstance(
                citation.get("endLine"), int
            ):
                error(
                    "decision_schema_invalid",
                    f"/witness/{claim_index}/citations/{citation_index}",
                    "Citation lines must be integers.",
                )
            elif (
                citation["startLine"] < source["startLine"]
                or citation["endLine"] > source["endLine"]
                or citation["startLine"] > citation["endLine"]
            ):
                error(
                    "citation_line_out_of_range",
                    f"/witness/{claim_index}/citations/{citation_index}",
                    "Citation is outside approved source range.",
                )
    if sorted(refs) != sorted(cited_refs):
        error("evidence_ref_set_mismatch", "/evidenceRefs", "Evidence refs must match cited refs.")
    result = decision.get("decision")
    structural_equivalence = (
        request.get("factIndex", {})
        .get("comparison", {})
        .get("sameTranslationUnitStructuralEquivalence", {})
    )
    if structural_equivalence.get("eligible") is True and result != "equivalent":
        error(
            "structural_equivalence_verdict_mismatch",
            "/decision",
            "The deterministic same-translation-unit rule requires equivalent.",
        )
    if result == "equivalent":
        categories = {claim.get("category") for claim in witness if isinstance(claim, dict)}
        for category in sorted(EQUIVALENT_CATEGORIES - categories):
            error(
                "equivalent_witness_missing",
                "/witness",
                f"Equivalent decision is missing {category} evidence.",
            )
        for category in EQUIVALENT_CATEGORIES:
            category_refs = {
                citation.get("refId")
                for claim in witness
                if isinstance(claim, dict) and claim.get("category") == category
                for citation in claim.get("citations", [])
                if isinstance(citation, dict)
            }
            if primary_refs - category_refs:
                error(
                    "equivalent_witness_one_sided",
                    "/witness",
                    f"{category} must cite both functions.",
                )
        if missing:
            error(
                "decision_schema_invalid",
                "/missingEvidence",
                "Equivalent decision cannot have missing evidence.",
            )
    elif result == "not_equivalent":
        if not any(
            claim.get("category") == "observable_difference"
            for claim in witness
            if isinstance(claim, dict)
        ):
            error(
                "observable_difference_missing",
                "/witness",
                "Not-equivalent requires an observable difference.",
            )
        if missing:
            error(
                "decision_schema_invalid",
                "/missingEvidence",
                "Not-equivalent cannot have missing evidence.",
            )
    elif result == "insufficient_evidence" and not missing:
        error(
            "missing_evidence_required",
            "/missingEvidence",
            "Insufficient evidence must list missing facts.",
        )
    errors.sort(key=lambda item: (item["path"], item["code"], item["message"]))
    validation: dict[str, Any] = {
        "schemaVersion": "wrapper-agent-validation-result/1.0",
        "validatorVersion": VALIDATOR_VERSION,
        "valid": not errors,
        "errors": errors,
    }
    if not errors:
        validation["normalizedDecision"] = json.loads(canonical_json(decision))
    return validation
