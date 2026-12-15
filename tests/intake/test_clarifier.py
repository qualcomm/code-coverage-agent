# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import unittest

from codecoverage_agent.intake import (
    ClarificationContext,
    ClarificationInput,
    IntakeClarifier,
    SessionIntent,
)
from codecoverage_agent.memory import MemoryContext


def catalog() -> dict[str, object]:
    return {
        "header_candidates": [
            {
                "candidate_id": "header:include/example_api.h",
                "label": "include/example_api.h",
                "path": "include/example_api.h",
                "source": "header",
                "evidence_count": 2,
                "api_node_ids": ["node-open", "node-close"],
            },
            {
                "candidate_id": "header:include/example_test_support.h",
                "label": "include/example_test_support.h",
                "path": "include/example_test_support.h",
                "source": "header",
                "evidence_count": 1,
                "api_node_ids": ["node-test-support"],
            },
            {
                "candidate_id": "header:network/other_api.hpp",
                "label": "network/other_api.hpp",
                "path": "network/other_api.hpp",
                "source": "header",
                "evidence_count": 3,
                "api_node_ids": ["node-other-1", "node-other-2", "node-other-3"],
            },
        ]
    }


class IntakeClarifierTests(unittest.TestCase):
    def context(self, memory: MemoryContext | None = None) -> ClarificationContext:
        return ClarificationContext(
            repository_catalog=catalog(),
            memory_context=memory or MemoryContext(reducer_version="test"),
        )

    def test_ambiguous_area_returns_multiple_evidenced_candidates_and_one_question(self) -> None:
        proposal = IntakeClarifier().propose(
            self.context(), ClarificationInput(text="Analyze Example symbols")
        )

        self.assertEqual("deterministic", proposal.mode)
        self.assertEqual("target-headers", proposal.question.key)
        self.assertIsNone(proposal.draft)
        self.assertEqual(2, len(proposal.candidates))
        self.assertTrue(all(item.evidence_count > 0 for item in proposal.candidates))
        self.assertTrue(all(item.source.startswith("codegraph") for item in proposal.candidates))

    def test_common_prose_does_not_accidentally_match_inside_a_candidate_label(self) -> None:
        proposal = IntakeClarifier().propose(
            self.context(), ClarificationInput(text="Which API surface should be covered?")
        )

        self.assertEqual((), proposal.candidates)
        self.assertIsNotNone(proposal.question)

    def test_rejected_candidates_are_not_repeated_in_the_next_conversation_turn(self) -> None:
        clarifier = IntakeClarifier()
        first = clarifier.propose(
            self.context(), ClarificationInput(text="Analyze Example symbols")
        )
        rejected = tuple(item.candidate_id for item in first.candidates)

        follow_up = clarifier.propose(
            self.context(),
            ClarificationInput(
                text="有没有和测试 folder 相匹配的 API？这些建议都不是我要找的。",
                rejected_candidate_ids=rejected,
            ),
        )

        self.assertTrue(
            set(rejected).isdisjoint(item.candidate_id for item in follow_up.candidates)
        )
        self.assertEqual("target-definition", follow_up.question.key)

    def test_confirmed_project_memory_enriches_but_does_not_confirm_candidate(self) -> None:
        memory = MemoryContext(
            reducer_version="test",
            confirmed_project={"headers": ["include/example_api.h"]},
        )
        proposal = IntakeClarifier().propose(
            self.context(memory), ClarificationInput(text="Analyze Example symbols")
        )

        remembered = next(
            item for item in proposal.candidates if item.label == "include/example_api.h"
        )
        self.assertIn("project-hard-signal", remembered.source)
        self.assertEqual(("include/example_api.h",), remembered.draft.headers)
        self.assertIsNotNone(proposal.question)
        self.assertIsNone(proposal.draft)

    def test_complete_header_fields_return_a_canonical_draft_without_a_question(self) -> None:
        draft = SessionIntent(headers=("example_api.h",))
        proposal = IntakeClarifier().propose(
            self.context(), ClarificationInput(text="custom APIs", draft=draft)
        )

        self.assertIsNone(proposal.question)
        self.assertEqual(("include/example_api.h",), proposal.draft.headers)

    def test_unique_header_filename_returns_reviewable_draft_not_confirmation(self) -> None:
        proposal = IntakeClarifier().propose(
            self.context(), ClarificationInput(text="example_api.h")
        )

        self.assertIsNone(proposal.question)
        self.assertEqual(("include/example_api.h",), proposal.draft.headers)

    def test_duplicate_header_filename_requires_an_explicit_path(self) -> None:
        value = catalog()
        value["header_candidates"].append(
            {
                "candidate_id": "header:legacy/example_api.h",
                "label": "legacy/example_api.h",
                "path": "legacy/example_api.h",
                "source": "header",
                "evidence_count": 1,
                "api_node_ids": ["node-legacy"],
            }
        )
        context = ClarificationContext(
            repository_catalog=value,
            memory_context=MemoryContext(reducer_version="test"),
        )

        proposal = IntakeClarifier().propose(
            context,
            ClarificationInput(text="example_api.h"),
        )

        self.assertIsNone(proposal.draft)
        self.assertIn("ambiguous", proposal.question.prompt)
        self.assertEqual(2, len(proposal.candidates))

    def test_empty_catalog_uses_manual_edit_fallback(self) -> None:
        context = ClarificationContext(
            repository_catalog={},
            memory_context=MemoryContext(reducer_version="test"),
        )
        proposal = IntakeClarifier().propose(context, ClarificationInput(text="unknown area"))

        self.assertEqual("manual", proposal.mode)
        self.assertEqual((), proposal.candidates)
        self.assertEqual("target-headers", proposal.question.key)


if __name__ == "__main__":
    unittest.main()
