from service.domain import taxonomy
from tests.business_support import RoutedCase


class SeedReferralWorkflow(RoutedCase):
    def test_rejects_synonym_cycle_atomically(self):
        proposal = self.spec["settings"] | {"synonyms": {
            "Capsicum sylvaticum": "Capsicum agreste", "Capsicum agreste": "Capsicum sylvaticum",
        }}
        self.set_policy()
        self.rejects(422, 0, {"version": "broken", "settings": proposal})
        self.assertEqual(self.call(2, {"day": self.day})["version"], "v1")

    def test_rejects_dangling_alias(self):
        proposal = self.spec["settings"] | {"synonyms": {"Capsicum sylvaticum": "Capsicum unknown"}}
        with self.assertRaisesRegex(ValueError, "No accepted name"):
            taxonomy.normalize_settings(proposal)

    def test_acceptance_name_has_complete_chain(self):
        self.populate()
        [candidate] = self.call(13, self.query())["results"]
        self.assertEqual(candidate["proof"]["query_chain"],
                         ["lycopersicon lycopersicum", "lycopersicon esculentum", "solanum lycopersicum"])
        self.assertEqual(candidate["proof"]["source_chain"], ["solanum lycopersicum"])

    def test_referral_carries_loan_policy_and_name_path(self):
        self.populate()
        result = self.issue()["result"]
        self.assertEqual(result["referral"]["accession"], "TOM-118")
        self.assertEqual(result["referral"]["accepted_name"], "solanum lycopersicum")
        self.assertEqual(result["versions"]["policy_version"], "v1")

    def test_expiry_is_inclusive(self):
        self.populate()
        on = self.call(13, self.query(day="2026-10-27"))
        after = self.call(13, self.query(day="2026-10-28"))
        self.assertEqual(on["total"], 1)
        self.assertEqual(after["excluded_totals"], {"viability_test_expired": 1})

    def test_zero_stock_rules_do_not_fall_back_to_historical_availability(self):
        self.populate()
        self.approve(2, config=self.spec["control"] | {"stock": 0}, begins=self.day)
        self.assertEqual(self.call(14, self.query(key=self.key))["reason"], "quantity_unavailable")
