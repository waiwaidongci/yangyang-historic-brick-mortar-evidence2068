"""Regression tests for the repaired West Window verification entry.

The scenario: four 28-day mortar specimens (one absorption over-limit) plus
59 supplementary seven-day cards on the same wall.  Before the repair the
65-document edition tripped the citation ceiling and the over-limit specimen
number vanished from the answer.  Archiving the supplementary cards must not
change the exact 28-day over-limit set.
"""
import math
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from service.application import Application
from service.domain import workflow
from service.errors import ServiceError

SHELF = "west-window-shelf"
WALL = {"site": "kiln-lane-house", "panel": "west-window",
        "recipe": "lime-west", "campaign": "west-28", "method": "capillary-scale-a"}
BRICK_SPECIMENS = ["W01", "W02", "W03", "W04"]
CAP_VALUES = {"W01": 900, "W02": 950, "W03": 1500, "W04": 1000}  # W03 exceeds [800,1200)


def wall_rows(include_seven_day=True):
    rows = [{
        "operation": "upsert", "scope": "published", "starts": 10, "until": 100,
        "document": "ref-28",
        "record": {"heading": "西窗墙板二十八天吸水参照",
                   "quotation": "28 天毛细比值范围 800 至不足 1200。",
                   **{k: v for k, v in WALL.items() if k != "method"},
                   "kind": "substrate-reference",
                   "details": {"day": 28, "method": WALL["method"],
                               "capillary_ratio_permille": [800, 1200],
                               "compression_mpa10": 60}},
    }, {
        "operation": "upsert", "scope": "published", "starts": 10, "until": 100,
        "document": "register-4",
        "record": {"heading": "西窗四件试件登记", "quotation": "W01 W02 W03 W04",
                   **{k: v for k, v in WALL.items() if k != "method"},
                   "kind": "sampling-register",
                   "details": {"samples": BRICK_SPECIMENS}},
    }]
    for sample in BRICK_SPECIMENS:
        rows.append({
            "operation": "upsert", "scope": "published", "starts": 10, "until": 100,
            "document": f"card-28-{sample}",
            "record": {"heading": f"{sample} 二十八天测量卡",
                       "quotation": f"{sample} 毛细比值 {CAP_VALUES[sample]}。",
                       **{k: v for k, v in WALL.items() if k != "method"},
                       "kind": "lab-check",
                       "details": {"day": 28, "method": WALL["method"],
                                   "capillary_ratio_permille": CAP_VALUES[sample],
                                   "compression_mpa10": 44, "sample": sample}},
        })
    if include_seven_day:
        for index in range(1, 60):
            rows.append({
                "operation": "upsert", "scope": "published", "starts": 10, "until": 100,
                "document": f"card-7-{index:02d}",
                "record": {"heading": f"七天龄期卡 {index}",
                           "quotation": f"七天卡 {index}",
                           **{k: v for k, v in WALL.items() if k != "method"},
                           "kind": "lab-check",
                           "details": {"day": 7, "method": WALL["method"],
                                       "capillary_ratio_permille": 700 + index,
                                       "compression_mpa10": 30,
                                       "sample": BRICK_SPECIMENS[index % 4]}},
            })
    return rows


class WestWindowVerificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "west.sqlite3"
        self.app = Application(self.db, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)
        self.app.dispatch("open-evidence-shelf", {"shelf": SHELF, "clock": 10})
        self.app.dispatch("register-audience", {
            "shelf": SHELF, "actor": "foreman", "expected_epoch": 0, "expires": 200,
            "role": "editor", "channels": ["conservation-desk"],
            "scopes": ["published"], "sponsor": "none"})

    def call(self, action, data):
        return self.app.dispatch(action, data)[0]

    def publish_edition(self, edition, generation, rows):
        staged = self.call("stage-mortar-lab-bundle", {
            "shelf": SHELF, "edition": edition, "expected_generation": generation,
            "rows": rows})
        self.assertEqual(staged["rejected"], [], staged["rejected"])
        return self.call("publish-mortar-lab-bundle", {
            "shelf": SHELF, "edition": edition, "expected_generation": generation})

    def seed_with_supplementary_cards(self):
        self.publish_edition("edition-with-59-seven-day", 0, wall_rows(True))

    def verify_payload(self, **changes):
        payload = {"shelf": SHELF, **WALL, "day": 28}
        payload.update(changes)
        return payload

    def test_verification_returns_exact_overlimit_batch_through_59_cards(self):
        self.seed_with_supplementary_cards()
        report = self.call("verify-west-window-batch", self.verify_payload())
        self.assertTrue(report["found"])
        self.assertEqual(report["register_samples"], BRICK_SPECIMENS)
        self.assertEqual(report["overlimit_specimens"], ["W03"])
        self.assertEqual(report["capillary_overlimit"], ["W03"])
        self.assertEqual(report["compression_overlimit"], [])
        self.assertEqual(report["observed"]["seven_day_card_count"], 59)
        self.assertEqual(report["observed"]["day_card_count"], 4)
        self.assertEqual(report["observed"]["card_counts_by_day"], {"7": 59, "28": 4})
        self.assertEqual(report["diagnostic"]["observed"]["outside_capillary_band"], ["W03"])
        self.assertIn("W03", report["recheck_input"]["overlimit_specimens"])

    def test_legacy_search_entry_no_longer_loses_specimen_beyond_citation_cap(self):
        self.seed_with_supplementary_cards()
        answer = self.call("find-mortar-compatibility-records", {
            "shelf": SHELF, "actor": "foreman", "channel": "conservation-desk",
            "query": {"words": "西窗 毛细吸水", **WALL}})
        self.assertEqual(answer["decision"]["state"], "mortar_compatibility_review")
        self.assertFalse(answer["decision"]["issuable"])
        self.assertEqual(answer["decision"]["diagnostic"]["observed"]
                         ["outside_capillary_band"], ["W03"])
        documents = {citation["document"] for citation in answer["citations"]}
        self.assertIn("card-28-W03", documents)
        self.assertIn("ref-28", documents)
        self.assertIn("register-4", documents)
        # The repaired path keeps the whole 28-day batch and drops the
        # unrelated seven-day cards from the bounded citation set.
        self.assertEqual(documents, {
            "ref-28", "register-4",
            "card-28-W01", "card-28-W02", "card-28-W03", "card-28-W04"})
        self.assertLessEqual(len(answer["citations"]), 64)

    def test_overlimit_set_identical_before_and_after_archiving_cards(self):
        self.seed_with_supplementary_cards()
        before = self.call("verify-west-window-batch", self.verify_payload())
        # Archive the 59 seven-day cards in a new reviewed edition (removals).
        removals = [{"operation": "remove", "document": f"card-7-{i:02d}"}
                    for i in range(1, 60)]
        self.publish_edition("edition-archived-seven-day", 1, removals)

        after_active = self.call("verify-west-window-batch", self.verify_payload())
        self.assertEqual(after_active["edition"], "edition-archived-seven-day")
        self.assertEqual(after_active["overlimit_specimens"], before["overlimit_specimens"])
        self.assertEqual(after_active["overlimit_specimens"], ["W03"])
        self.assertEqual(after_active["observed"]["seven_day_card_count"], 0)
        self.assertEqual(after_active["observed"]["day_card_count"], 4)

        # The pre-archive edition remains readable by its edition id.
        before_snapshot = self.call("verify-west-window-batch",
                                    self.verify_payload(edition="edition-with-59-seven-day"))
        self.assertEqual(before_snapshot["overlimit_specimens"], ["W03"])
        self.assertEqual(before_snapshot["observed"]["seven_day_card_count"], 59)

        # The legacy search on the archived edition reports the same batch.
        answer = self.call("find-mortar-compatibility-records", {
            "shelf": SHELF, "actor": "foreman", "channel": "conservation-desk",
            "query": {"words": "西窗 毛细吸水", **WALL}})
        self.assertEqual(answer["decision"]["diagnostic"]["observed"]
                         ["outside_capillary_band"], ["W03"])

    def test_thirty_consecutive_verification_reads_p95_under_150_ms(self):
        self.seed_with_supplementary_cards()
        payload = self.verify_payload()
        for _ in range(5):
            self.call("verify-west-window-batch", payload)
        elapsed = []
        for _ in range(30):
            started = time.perf_counter()
            self.call("verify-west-window-batch", payload)
            elapsed.append((time.perf_counter() - started) * 1000.0)
        elapsed.sort()
        p95_index = math.ceil(0.95 * len(elapsed)) - 1
        p95 = elapsed[p95_index]
        self.assertLess(p95, 150.0, f"P95 verification read was {p95:.2f} ms")

    def test_unknown_shelf_is_a_structured_404(self):
        with self.assertRaises(ServiceError) as caught:
            self.call("verify-west-window-batch", {"shelf": "ghost-shelf", **WALL})
        self.assertEqual((caught.exception.status, caught.exception.code),
                         (404, "shelf_unknown"))


if __name__ == "__main__":
    unittest.main()
