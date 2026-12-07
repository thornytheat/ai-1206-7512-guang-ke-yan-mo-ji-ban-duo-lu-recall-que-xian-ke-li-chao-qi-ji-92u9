"""Unit tests for SMIF/FOUP cassette Hamilton largest-remainder quota allocation."""

from __future__ import annotations

import unittest

from photomask_blank_recall.cassette_quota_divider import (
    CassettePodSpec,
    CassetteQuotaDividerService,
    CassetteQuotaError,
)


class TestCassetteQuotaDivider(unittest.TestCase):
    def setUp(self) -> None:
        self.pods = [
            CassettePodSpec("SMIF-A", "SMIF", "BAY-1", min_reserve=1, max_capacity=12, demand_weight=0.50),
            CassettePodSpec("SMIF-B", "SMIF", "BAY-2", min_reserve=1, max_capacity=10, demand_weight=0.30),
            CassettePodSpec("FOUP-C", "FOUP", "BAY-3", min_reserve=0, max_capacity=5, demand_weight=0.20),
            CassettePodSpec("SMIF-D", "SMIF", "BAY-4", min_reserve=1, max_capacity=14, demand_weight=0.40),
        ]
        self.divider = CassetteQuotaDividerService(self.pods)

    def test_hamilton_conservation_prime_totals(self) -> None:
        for target in (7, 13, 17, 23, 37):
            plan = self.divider.allocate(target)
            self.assertTrue(plan.conservation_verified)
            self.assertEqual(plan.effective_target_lots, target)
            self.assertEqual(plan.total_allocated_lots, target)
            self.assertEqual(sum(line.allocated_lots for line in plan.lines), target)
            for line in plan.lines:
                self.assertGreaterEqual(line.allocated_lots, line.min_reserve)
                self.assertLessEqual(line.allocated_lots, line.max_capacity)

    def test_saturated_cassette_spills_excess_to_open_pods(self) -> None:
        # Weight FOUP-C (max_capacity=5) heavily; excess beyond 5 must spill cleanly to others.
        plan = self.divider.allocate(
            20,
            weights_by_cassette={"SMIF-A": 1.0, "SMIF-B": 1.0, "FOUP-C": 95.0, "SMIF-D": 3.0},
        )
        by_id = {line.cassette_id: line for line in plan.lines}
        self.assertEqual(by_id["FOUP-C"].allocated_lots, 5)
        self.assertEqual(plan.total_allocated_lots, 20)
        self.assertTrue(plan.conservation_verified)

    def test_zero_weights_fall_back_to_uniform_distribution(self) -> None:
        plan = self.divider.allocate(
            11,
            weights_by_cassette={"SMIF-A": 0.0, "SMIF-B": 0.0, "FOUP-C": 0.0, "SMIF-D": 0.0},
        )
        self.assertEqual(plan.total_allocated_lots, 11)
        self.assertTrue(plan.conservation_verified)

    def test_target_below_reserve_floor_clamps_to_reserve_sum(self) -> None:
        plan = self.divider.allocate(1)
        self.assertEqual(plan.effective_target_lots, 3)
        self.assertEqual(plan.total_allocated_lots, 3)

    def test_target_above_total_capacity_clamps_to_total_capacity(self) -> None:
        plan = self.divider.allocate(999)
        self.assertEqual(plan.effective_target_lots, 41)
        self.assertEqual(plan.total_allocated_lots, 41)
        for line in plan.lines:
            self.assertEqual(line.allocated_lots, line.max_capacity)

    def test_invalid_bounds_and_negative_lots_raise_error(self) -> None:
        with self.assertRaises(CassetteQuotaError):
            self.divider.allocate(-1)
        with self.assertRaises(CassetteQuotaError):
            CassetteQuotaDividerService([])
        with self.assertRaises(CassetteQuotaError):
            CassettePodSpec.from_dict({"cassette_id": "BAD", "min_reserve": 5, "max_capacity": 3})


if __name__ == "__main__":
    unittest.main()
