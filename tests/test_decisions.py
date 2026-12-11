"""Validate concrete source-backed decisions and case-specific degradation."""
from service.domain import decisions
from tests.test_cycle import EvidenceCase


class SharedDecisionTests(EvidenceCase):
    def test_validation_rejects_bad_fixture_document(self):
        with self.assertRaises(ValueError):
            decisions.validate(self.sample["initial"]["rows"][-1]["record"])

    def test_foreign_question_fields_are_rejected(self):
        with self.assertRaises(ValueError):
            decisions.query(self.sample["request"]["query"] | {"secret": "not-a-question"})

    def test_issued_quotes_are_exact_indexed_text(self):
        self.seed()
        result = self.find()
        originals = {entry["document"]: entry["record"] for entry in self.sample["initial"]["rows"]}
        self.assertEqual(result["decision"], self.sample["first"])
        self.assertTrue(result["citations"])
        for citation in result["citations"]:
            with self.subTest(document=citation["document"]):
                self.assertEqual(citation["quotation"], originals[citation["document"]]["quotation"])
                self.assertEqual(len(citation["reference"]), 64)
                self.assertEqual(citation["edition"], "morning-edition")

    def test_business_constraints_cannot_be_replaced_with_keywords(self):
        self.seed()
        value = self.find(words="unrelated lexical wording")
        self.assertEqual(value["decision"], self.sample["first"])
        self.action("stage", self.sample["revised"])
        self.publish(self.sample["revised"])
        current = self.find(words="unrelated lexical wording")
        self.assertEqual(current["decision"], self.sample["second"])

    def test_first_query_and_follow_up_differ_after_refinement(self):
        self.seed()
        request = self.sample["request"]
        result = self.call("compare-evidence-questions", request | {"against": request["query"] | self.sample["changes"]})
        self.assertNotEqual(result["first"], result["second"])


class MortarReviewTests(EvidenceCase):
    def test_wrong_curing_day_is_missing_not_an_alternate_match(self):
        self.seed()
        row = self.sample["initial"]["rows"][3]
        details = row["record"]["details"] | {"day": 27}
        self.patch("short-cure", [row | {"record": row["record"] | {"details": details}}])
        diagnostic = self.action("diagnose", self.sample["request"])
        self.assertEqual(diagnostic["violation_count"], 1)
        self.assertEqual(diagnostic["diagnostic"]["observed"]["missing_samples"], ["P02"])

    def test_equal_compression_ceiling_but_exclusive_capillary_end(self):
        self.seed()
        row = self.sample["initial"]["rows"][3]
        details = row["record"]["details"] | {"compression_mpa10": 56, "capillary_ratio_permille": 1210}
        self.patch("measurement-boundary", [row | {"record": row["record"] | {"details": details}}])
        self.assertEqual(self.find()["decision"]["diagnostic"]["failed"], ["capillary_band"])

    def test_extra_test_does_not_replace_registered_sample(self):
        self.seed()
        row = self.sample["initial"]["rows"][3]
        details = row["record"]["details"] | {"sample": "P99"}
        self.patch("off-register-test", [row | {"record": row["record"] | {"details": details}}])
        diagnostic = self.find()["decision"]["diagnostic"]
        self.assertEqual(diagnostic["failed"], ["sample_coverage", "register_scope"])
        self.assertEqual(diagnostic["observed"]["unregistered_samples"], ["P99"])

    def test_multiple_measurements_for_one_id_are_not_silently_averaged(self):
        self.seed()
        self.amend("duplicate-slip", {}, source_index=2)
        observed = self.find()["decision"]["diagnostic"]
        self.assertEqual(observed["failed"], ["unique_samples"])
        self.assertEqual(observed["observed"]["repeated_samples"], ["P01"])
