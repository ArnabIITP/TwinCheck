from __future__ import annotations

import copy
import unittest

from twincheck.explore.scheduler import _select_next_variant
from twincheck.explore.shrinker import _minimize_steps, _target_failure
from twincheck.explore.variants import (
    _valid_variant,
    generate_sequence_variants,
)


def base_sequence():
    return {
        "schema_version": 1,
        "name": "captured-cart-workflow",
        "steps": [
            {
                "name": "create-cart",
                "method": "POST",
                "path": "/carts",
                "body": {"currency": "USD"},
                "capture": {"cart_id": "/body/id"},
            },
            {"name": "health-check", "method": "GET", "path": "/health"},
            {
                "name": "read-cart",
                "method": "GET",
                "path": "/carts/{{cart_id}}",
            },
        ],
    }


class StatefulExploreModuleTests(unittest.TestCase):
    def test_variant_generation_is_seeded_and_does_not_mutate_the_base(self):
        source = base_sequence()
        original = copy.deepcopy(source)
        first = generate_sequence_variants(source, max_cases=24, seed=19)
        second = generate_sequence_variants(source, max_cases=24, seed=19)
        self.assertEqual(
            [(item.mutation_type, item.sha256) for item in first],
            [(item.mutation_type, item.sha256) for item in second],
        )
        self.assertEqual(source, original)
        self.assertTrue(all(_valid_variant(item.sequence) for item in first))

    def test_variant_validation_rejects_a_consumer_without_its_capture(self):
        invalid = {
            "schema_version": 1,
            "steps": [
                {"name": "read-cart", "method": "GET", "path": "/carts/{{cart_id}}"}
            ],
        }
        self.assertFalse(_valid_variant(invalid))

    def test_step_shrinker_keeps_capture_producer_and_consumer_together(self):
        source = base_sequence()
        seen_candidates = []

        def run_candidate(candidate):
            seen_candidates.append(candidate)
            names = [step["name"] for step in candidate["steps"]]
            if "create-cart" in names and "read-cart" in names:
                return {
                    "findings": [{
                        "step_results": [{
                            "name": "read-cart",
                            "differences": ["stdout"],
                        }]
                    }]
                }
            return {"findings": []}

        minimized, trials, budget_hit = _minimize_steps(
            source,
            target_name="read-cart",
            target_categories={"stdout"},
            run_candidate=run_candidate,
            trial_budget=20,
        )
        names = [step["name"] for step in minimized["steps"]]
        self.assertIn("create-cart", names)
        self.assertIn("read-cart", names)
        self.assertNotIn("health-check", names)
        self.assertGreater(trials, 0)
        self.assertFalse(budget_hit)
        self.assertTrue(all(_valid_variant(candidate) for candidate in seen_candidates))

    def test_target_failure_extraction_is_stable_and_specific(self):
        failure = {
            "step_results": [
                {"name": "create-cart", "differences": []},
                {"name": "read-cart", "differences": ["stdout", "status"]},
            ]
        }
        self.assertEqual(
            _target_failure(failure),
            ("read-cart", {"stdout", "status"}),
        )

    def test_adaptive_scheduler_uses_deterministic_tie_breaks(self):
        source = base_sequence()
        pending = generate_sequence_variants(source, max_cases=16, seed=23)
        tie_rank = {variant.sha256: float(index) for index, variant in enumerate(pending)}
        kwargs = {
            "base_sequence": source,
            "attempted_features": set(),
            "category_counts": {},
            "step_interest": {},
            "tie_rank": tie_rank,
        }
        selected_one, details_one = _select_next_variant(list(pending), **kwargs)
        selected_two, details_two = _select_next_variant(list(pending), **kwargs)
        self.assertIsNotNone(selected_one)
        self.assertEqual(selected_one.sha256, selected_two.sha256)
        self.assertEqual(details_one, details_two)


if __name__ == "__main__":
    unittest.main()
