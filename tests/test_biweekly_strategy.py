import unittest

from scripts import biweekly_strategy as candidate
from scripts import edge_calibration as calibration
from scripts import market_strategy as market
from test_edge_calibration import day, race


class BiweeklyStrategyTests(unittest.TestCase):
    def test_shadow_does_not_backfill_or_change_existing_baseline(self):
        item = day()
        state = race(item)
        snapshot = state["snapshots"]["t10"]
        snapshot["phase"] = "t15"
        snapshot["observed_at"] = "2026-12-25T00:50:00Z"
        report = calibration.build_report([], "2026-12-25", "model-a")
        before = calibration.shadow_snapshot(snapshot, report)
        self.assertNotIn("biweeklyExperimentId", before)
        snapshot["observed_at"] = "2026-12-26T00:50:00Z"
        report = calibration.build_report([], "2026-12-26", "model-a")
        after = calibration.shadow_snapshot(snapshot, report)
        self.assertFalse(after["purchaseEnabled"])
        raw, odds = snapshot["exhibition"], snapshot["odds"]
        self.assertEqual(after["biweeklyDecisions"]["baseline"],
                         market.selections(raw, odds)["marketBaseline"])
        self.assertEqual(before["marketDecisions"], after["marketDecisions"])

    def test_forward_requires_frozen_full_supported_preclose_decisions(self):
        flags = [True] + [False] * 119
        shadow = {"biweeklyExperimentId": candidate.EXPERIMENT,
                  "biweeklyDecisions": dict.fromkeys(candidate.VARIANTS, flags)}
        row = {"date": "2026-12-26", "race_id": "race", "phase": "t15", "shadow_valid": True,
               "shadow": shadow, "winner": 0, "payout": 500, "odds": [50] * 120}
        self.assertEqual(candidate.forward([row])["all"]["blend75"]["payout"], 500)
        for override in ({"shadow_valid": False}, {"date": "2026-12-25"},
                         {"shadow": {}}, {"shadow": {**shadow, "biweeklyDecisions": None}},
                         {"shadow": {**shadow, "biweeklyDecisions": dict.fromkeys(candidate.VARIANTS, [None] * 120)}}):
            self.assertEqual(candidate.forward([{**row, **override}])["recordedRaces"], 0)


if __name__ == "__main__":
    unittest.main()
