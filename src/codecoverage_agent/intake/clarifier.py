# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Finite Intake clarification over repository-backed product headers."""

from __future__ import annotations

import re
from collections.abc import Mapping

from .codegraph import RepositoryCatalogBuilder
from .header_catalog import parse_header_references
from .models import (
    ClarificationCandidate,
    ClarificationContext,
    ClarificationInput,
    ClarificationProposal,
    ClarificationQuestion,
    SessionIntent,
)


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" + ("" if number == 1 else "s")


class IntakeClarifier:
    """Converge free-form intent on one or more grounded product headers."""

    QUESTION_KEY = "target-headers"
    TARGET_DEFINITION_KEY = "target-definition"
    MAX_CANDIDATES = 5
    MAX_MODEL_CANDIDATES = 40

    def model_candidates(
        self, context: ClarificationContext, input_value: ClarificationInput
    ) -> tuple[ClarificationCandidate, ...]:
        """Give the model a wider evidence pool than the five UI shortcuts."""
        return self._candidates(context, input_value)[: self.MAX_MODEL_CANDIDATES]

    def propose(
        self,
        context: ClarificationContext,
        input_value: ClarificationInput,
    ) -> ClarificationProposal:
        candidates = self._candidates(context, input_value)
        return self._deterministic(context, input_value, candidates)

    def _candidates(
        self,
        context: ClarificationContext,
        input_value: ClarificationInput,
    ) -> tuple[ClarificationCandidate, ...]:
        rejected = set(input_value.rejected_candidate_ids)
        selected_paths = {
            self._normalize_path(str(path))
            for path in (context.current_intent or {}).get("headers", ())
        }
        remembered = context.memory_context.confirmed_project.get("headers", ())
        remembered_paths = {self._normalize_path(str(value)) for value in remembered}
        candidates: list[tuple[tuple[int, ...], ClarificationCandidate]] = []
        products = tuple(
            str(value) for value in (context.path_config or {}).get("product_paths", ())
        )
        for item in context.repository_catalog.get("header_candidates", ()):
            if not isinstance(item, Mapping) or item.get("source") != "header":
                continue
            path = str(item.get("path") or item.get("label") or "").strip()
            candidate_id = str(item.get("candidate_id") or f"header:{path}")
            if not path:
                continue
            relative = self._product_relative(path, products)
            filename = relative.rsplit("/", 1)[-1]
            stem = filename.rsplit(".", 1)[0]
            explicitly_named = self._normalize_path(input_value.text) in {
                self._normalize_path(path),
                filename,
                stem,
            }
            if candidate_id in rejected and not explicitly_named:
                continue
            if self._normalize_path(path) in selected_paths and not explicitly_named:
                continue
            filename_score = self._relevance(input_value.text, stem)
            symbol_score = max(
                (
                    self._relevance(input_value.text, str(name))
                    for name in item.get("declarations", ())
                ),
                default=0,
            )
            path_score = self._relevance(input_value.text, relative)
            calls = tuple(item.get("test_call_evidence") or ())
            references = tuple(item.get("test_references") or ())
            framework = bool(
                re.search(
                    r"(?:^|/)(?:gtest(?:-[\d.]+)?|gmock|googletest|googlemock)(?:/|$)", relative
                )
            )
            if framework and not re.search(
                r"\b(?:gtest|gmock|googletest|googlemock)\b", input_value.text, re.I
            ):
                continue
            if not (filename_score or symbol_score or path_score or calls or references):
                continue
            same_as_remembered = self._normalize_path(path) in remembered_paths
            api_count = len(tuple(item.get("api_node_ids") or ()))
            unresolved = len(tuple(item.get("unresolved_declarations") or ()))
            diagnostics = tuple(item.get("diagnostics") or ())
            source = "codegraph:header"
            reasons = []
            if calls:
                example = calls[0]
                reasons.append(
                    f"Test call path: {example['test_file']} → {example['api']} "
                    f"({_count(example['distance'], 'call step')})."
                )
            if filename_score:
                reasons.append("Header filename matches your target.")
            elif symbol_score:
                reasons.append("Declared symbol names match your target.")
            elif path_score:
                reasons.append("Product-relative module path matches your target.")
            if references:
                reasons.append(
                    "Included by selected test source: " + ", ".join(references[:2]) + "."
                )
            if diagnostics or not api_count:
                reasons.append(
                    f"{_count(api_count, 'declaration')} matched; {unresolved} unresolved"
                    + ("; parser diagnostics present" if diagnostics else "")
                    + ". Review required before analysis."
                )
            elif unresolved:
                reasons.append(
                    f"{_count(api_count, 'declaration')} matched to CodeGraph; {unresolved} "
                    "without an implementation in this Build will not be counted."
                )
            else:
                reasons.append(f"{_count(api_count, 'declaration')} matched to CodeGraph.")
            if same_as_remembered:
                source += "+project-hard-signal"
                reasons.append("This Profile previously confirmed the same header.")
            exact_stem = int(self._normalized(input_value.text) == self._normalized(stem))
            score = (
                exact_stem,
                int(bool(calls)),
                -min((int(call["distance"]) for call in calls), default=1000000),
                filename_score,
                symbol_score,
                int(bool(references)),
                path_score,
                int(same_as_remembered),
            )
            candidates.append(
                (
                    score,
                    ClarificationCandidate(
                        candidate_id=candidate_id,
                        label=path,
                        source=source,
                        evidence_count=api_count,
                        reason=" ".join(reasons),
                        draft=self._draft_for_headers((path,)),
                        test_call_evidence=calls,
                    ),
                )
            )
        return tuple(
            item
            for _, item in sorted(
                candidates,
                key=lambda pair: (tuple(-part for part in pair[0]), pair[1].label.casefold()),
            )
        )

    @classmethod
    def _product_relative(cls, path: str, products: tuple[str, ...]) -> str:
        normalized = cls._normalize_path(path)
        for product in sorted(products, key=len, reverse=True):
            prefix = cls._normalize_path(product)
            if prefix and normalized.startswith(prefix + "/"):
                return normalized[len(prefix) + 1 :]
        return normalized

    def _deterministic(
        self,
        context: ClarificationContext,
        input_value: ClarificationInput,
        candidates: tuple[ClarificationCandidate, ...],
    ) -> ClarificationProposal:
        references = None
        if input_value.draft:
            references = input_value.draft.headers
        if references is None:
            references = parse_header_references(input_value.text)
        if references:
            try:
                selected = RepositoryCatalogBuilder.resolve_headers(
                    context.repository_catalog,
                    tuple(references),
                )
            except ValueError as error:
                matching = self._matching_reference_candidates(candidates, tuple(references))
                offered = matching or candidates[: self.MAX_CANDIDATES]
                return ClarificationProposal(
                    mode="conversation",
                    candidates=offered,
                    question=ClarificationQuestion(
                        key=self.QUESTION_KEY,
                        prompt=str(error),
                        option_ids=tuple(item.candidate_id for item in offered),
                    ),
                    draft=None,
                )
            selected_paths = tuple(
                str(item.get("path") or item.get("label") or "") for item in selected
            )
            selected_path_set = set(selected_paths)
            return ClarificationProposal(
                mode="deterministic",
                candidates=tuple(item for item in candidates if item.label in selected_path_set),
                question=None,
                draft=self._draft_for_headers(selected_paths),
            )

        if input_value.rejected_candidate_ids and (
            not candidates
            or (
                self._is_rejection(input_value.text)
                and not any(self._relevance(input_value.text, item.label) for item in candidates)
            )
        ):
            return ClarificationProposal(
                mode="conversation",
                candidates=(),
                question=ClarificationQuestion(
                    key=self.TARGET_DEFINITION_KEY,
                    prompt=self._target_definition_prompt(input_value.text),
                ),
                draft=None,
                notice="Previously offered headers were excluded from this Intake conversation.",
            )

        offered = candidates[: self.MAX_CANDIDATES]
        if offered:
            return ClarificationProposal(
                mode="deterministic",
                candidates=offered,
                question=ClarificationQuestion(
                    key=self.QUESTION_KEY,
                    prompt=(
                        "Which product header or headers define the API surface you want to "
                        "measure? These repository-backed suggestions are optional; you can also "
                        "reply with a header path, filename, or a clearer description."
                    ),
                    option_ids=tuple(item.candidate_id for item in offered),
                ),
                draft=None,
            )

        return ClarificationProposal(
            mode="manual",
            candidates=(),
            question=ClarificationQuestion(
                key=self.QUESTION_KEY,
                prompt=(
                    "I could not find a header matching this target in the selected product. "
                    "Enter the header path or filename, or describe where that public API is "
                    "declared."
                ),
            ),
            draft=None,
            notice="Header discovery needs more information before a scope can be prepared.",
        )

    @classmethod
    def _matching_reference_candidates(
        cls,
        candidates: tuple[ClarificationCandidate, ...],
        references: tuple[str, ...],
    ) -> tuple[ClarificationCandidate, ...]:
        normalized = tuple(cls._normalize_path(value) for value in references)
        return tuple(
            candidate
            for candidate in candidates
            if any(
                cls._normalize_path(candidate.label) == reference
                or cls._normalize_path(candidate.label).endswith(f"/{reference}")
                or cls._normalize_path(candidate.label).rsplit("/", 1)[-1]
                == reference.rsplit("/", 1)[-1]
                for reference in normalized
            )
        )[: cls.MAX_CANDIDATES]

    @staticmethod
    def _draft_for_headers(paths: tuple[str, ...]) -> SessionIntent:
        canonical = tuple(dict.fromkeys(path.replace("\\", "/").strip("/") for path in paths))
        return SessionIntent(headers=canonical)

    @classmethod
    def _relevance(cls, text: str, label: str) -> int:
        normalized_text = cls._normalized(text)
        if not normalized_text:
            return 0
        tokens = {
            token
            for token in re.findall(r"[a-z0-9]+", normalized_text)
            if len(token) >= 3
            and token
            not in {
                "api",
                "apis",
                "scope",
                "surface",
                "should",
                "covered",
                "symbols",
                "suggestions",
                "match",
                "mean",
                "use",
                "both",
                "coverage",
                "analysis",
                "analyze",
                "and",
                "for",
                "from",
                "header",
                "none",
                "that",
                "the",
                "these",
                "this",
                "those",
                "what",
                "which",
                "with",
            }
        }
        normalized_label = cls._normalized(label)
        return sum(token in normalized_label for token in tokens)

    @staticmethod
    def _is_rejection(text: str) -> bool:
        return bool(
            re.search(
                r"\bnone\b|\bneither\b|\b(?:do not|don't|doesn't) match\b|都不是|都不对|不匹配|不符合",
                text,
                re.I,
            )
        )

    @staticmethod
    def _target_definition_prompt(text: str) -> str:
        has_chinese = bool(re.search(r"[\u3400-\u9fff]", text))
        test_related = bool(
            re.search(r"\btest(?:s| path| folder)?\b|测试", text, flags=re.IGNORECASE)
        )
        if has_chinese and test_related:
            return (
                "明白，这些头文件不是你要找的，我不会再重复它们。仅用 Test Path 中已经调用的 "
                "API 作为目标集合会形成循环定义并隐藏未覆盖 API。请告诉我测试对应的产品头文件"
                "路径、文件名或功能类别。"
            )
        if test_related:
            return (
                "Understood — I will not repeat those headers. The selected Test Path cannot "
                "define the denominator by itself because that would hide untested APIs. Tell me "
                "the product header path, filename, or functional area those tests should cover."
            )
        if has_chinese:
            return (
                "明白，我不会再重复这些头文件。请提供产品头文件路径或文件名；如果不知道，"
                "请描述 API 所属的功能类别，我会继续根据仓库证据缩小范围。"
            )
        return (
            "Understood — I will not repeat those headers. Enter a product header path or "
            "filename, or describe the API's functional area so I can narrow it down using the "
            "repository."
        )

    @staticmethod
    def _normalized(value: str) -> str:
        return " ".join(re.findall(r"[a-z0-9]+", value.casefold()))

    @staticmethod
    def _normalize_path(value: str) -> str:
        return value.strip().strip("`\"'").replace("\\", "/").strip("/").casefold()
