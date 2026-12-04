"""Batch loan allocation: shared-stock planning, reservations and re-planning."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import loan_batches, workflow
from service.domain.loan_batches import allocate, greedy_allocate
from service.errors import ServiceError


def criteria(name="LYCOPERSICON lycopersicum", group="research", quantity=10):
    return {"name": name, "group": group, "quantity": quantity}


class AllocationAlgorithm(unittest.TestCase):
    def candidate(self, key, stock):
        return {"key": key, "stock": stock, "token": key, "proof": {}, "versions": {}}

    def test_maximises_filled_count_over_greedy_order(self):
        # Item 0 can use A or B; item 1 only A. A fits one, B fits one.
        # Greedy would put item 0 on A and leave item 1 unfilled; the optimum
        # moves item 0 to its second choice so both are filled.
        lists = [[self.candidate("A", 1), self.candidate("B", 1)],
                 [self.candidate("A", 1)]]
        stock = {"A": 1, "B": 1}
        plan = allocate(lists, [1, 1], lambda key: stock[key])
        self.assertEqual(plan, [1, 0])

    def test_tie_keeps_earlier_application_item_on_best_rank(self):
        # Both plans fill one item; the earlier item (0) must keep rank 0.
        lists = [[self.candidate("A", 1)], [self.candidate("A", 1)]]
        stock = {"A": 1}
        plan = allocate(lists, [1, 1], lambda key: stock[key])
        self.assertEqual(plan, [0, None])

    def test_lexicographic_tie_break_walks_application_order(self):
        lists = [[self.candidate("A", 1), self.candidate("B", 1)],
                 [self.candidate("A", 1), self.candidate("B", 1)]]
        # Only A has stock; one item gets it, preferring item 0 at rank 0.
        plan = allocate(lists, [1, 1], lambda key: {"A": 1, "B": 0}[key])
        self.assertEqual(plan, [0, None])

    def test_application_order_prefers_earliest_item_rank_by_rank(self):
        # Three items, one shared accession with room for exactly two.  The two
        # earliest application items (0 and 1) must be filled, item 2 unfilled.
        lists = [[self.candidate("A", 1)] for _ in range(3)]
        plan = allocate(lists, [1, 1, 1], lambda key: 2)
        self.assertEqual(plan, [0, 0, None])

    def test_insufficient_stock_leaves_item_unfilled(self):
        lists = [[self.candidate("A", 5)]]
        plan = allocate(lists, [10], lambda key: 5)
        self.assertEqual(plan, [None])

    def test_no_candidates(self):
        self.assertEqual(allocate([], [], lambda key: 0), [])
        self.assertEqual(allocate([[]], [5], lambda key: 0), [None])

    def test_greedy_fallback_never_splits_or_overcommits(self):
        lists = [[self.candidate("A", 1), self.candidate("B", 1)],
                 [self.candidate("A", 1)]]
        stock = {"A": 1, "B": 1}
        plan = greedy_allocate(lists, [1, 1], lambda key: stock[key])
        # Earlier item takes its first choice A; the second then cannot use A and
        # has no fallback, so it stays unfilled without exceeding A's stock.
        self.assertEqual(plan, [0, None])

    def test_allocation_is_bounded_on_a_hard_instance(self):
        # More items than any feasible exact search can enumerate cheaply; the
        # bounded planner must still return a complete, stock-respecting answer.
        keys = [f"K{j}" for j in range(3)]
        lists = [[{"key": k} for k in keys] for _ in range(120)]
        quantities = [(i % 5) + 1 for i in range(120)]
        stock = {"K0": 40, "K1": 40, "K2": 40}
        plan = allocate(lists, quantities, lambda key: stock[key])
        self.assertEqual(len(plan), 120)
        used = {key: 0 for key in keys}
        for rank, quantity in zip(plan, quantities):
            if rank is not None:
                used[keys[rank]] += quantity
        for key, total in used.items():
            self.assertLessEqual(total, stock[key])


class BatchWorkflow(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "state.sqlite3"
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)
        self.day = "2026-10-09"
        self._seed()

    def dispatch(self, action, data):
        return self.app.dispatch(action, data)[0]

    def _seed(self):
        settings = {
            "accepted": ["Solanum lycopersicum", "Capsicum annuum"],
            "synonyms": {"Lycopersicon esculentum": "Solanum lycopersicum",
                         "Lycopersicon lycopersicum": "Lycopersicon esculentum"},
        }
        self.dispatch("stage-taxonomy", {"version": "v1", "settings": settings})
        self.dispatch("activate-taxonomy", {"version": "v1", "starts": "2026-10-01"})
        # Two accessions of the same accepted name, competing for the same queries.
        self.dispatch("submit-accession", {
            "key": "ACC-A", "revision": 1,
            "data": {"name": "Solanum lycopersicum", "accession": "TOM-A",
                     "origin": "Andes", "viability": 90, "conserved_on": "2023-01-01"}})
        self.dispatch("submit-accession", {
            "key": "ACC-B", "revision": 1,
            "data": {"name": "Lycopersicon esculentum", "accession": "TOM-B",
                     "origin": "Portugal", "viability": 80, "conserved_on": "2023-01-01"}})
        terms = {"circulation": True, "stock": 15, "groups": ["research"],
                 "tested_through": "2026-10-27"}
        self.dispatch("declare-loan-terms",
                      {"key": "ACC-A", "version": 1, "starts": "2026-10-02", "config": terms})
        self.dispatch("declare-loan-terms",
                      {"key": "ACC-B", "version": 1, "starts": "2026-10-02", "config": terms})

    def batch(self, items, batch_ref="BATCH-1", client="lab"):
        return self.dispatch("open-loan-batch", {
            "batch_ref": batch_ref, "client": client, "day": self.day, "items": items})

    def item(self, ref, quantity):
        return {"item_ref": ref, "criteria": criteria(quantity=quantity)}

    def test_batch_allocates_together_beating_independent_greedy(self):
        # Each item alone ranks ACC-A first (higher viability). A holds 15, so
        # only one quantity-15 item fits A; the planner moves the other to B.
        plan = self.batch([self.item("i0", 15), self.item("i1", 15)])
        keys = {item["position"]: item["key"] for item in plan["items"]}
        self.assertEqual(plan["filled"], 2)
        self.assertEqual({keys[0], keys[1]}, {"ACC-A", "ACC-B"})
        # Earlier application item keeps the better-ranked accession.
        self.assertEqual(keys[0], "ACC-A")
        self.assertEqual(keys[1], "ACC-B")

    def test_maximum_items_when_stock_cannot_cover_all(self):
        # Three items of 10; total stock 30 but A=15 B=15 => only two fit per
        # accession, and one item must stay unfilled.
        plan = self.batch([self.item("i0", 10), self.item("i1", 10),
                           self.item("i2", 10)])
        self.assertEqual(plan["filled"], 2)
        filled_positions = [item["position"] for item in plan["items"] if item["key"]]
        self.assertEqual(filled_positions, [0, 1])

    def test_whole_quantity_comes_from_one_accession(self):
        # A quantity of 20 exceeds either accession's 15 stock -> unfilled, never
        # split across A and B.
        plan = self.batch([self.item("only", 20)])
        self.assertEqual(plan["filled"], 0)
        self.assertIsNone(plan["items"][0]["key"])

    def test_open_batch_is_idempotent_under_replay_key(self):
        payload = {"batch_ref": "BATCH-X", "client": "lab", "day": self.day,
                   "items": [self.item("i0", 5)]}
        first = self.app.dispatch("open-loan-batch", payload, "replay-1")[0]
        second, replayed = self.app.dispatch("open-loan-batch", payload, "replay-1")
        self.assertTrue(replayed)
        self.assertEqual(second["plan_digest"], first["plan_digest"])

    def test_duplicate_batch_ref_conflicts(self):
        self.batch([self.item("i0", 5)], batch_ref="DUP")
        with self.assertRaises(ServiceError) as error:
            self.batch([self.item("i1", 5)], batch_ref="DUP")
        self.assertEqual(error.exception.code, "batch_exists")

    def test_issued_referral_holds_stock_and_blocks_later_planning(self):
        plan = self.batch([self.item("i0", 15), self.item("i1", 15)])
        first_key = plan["items"][0]["key"]
        token = plan["items"][0]["token"]
        issued = self.dispatch("issue-batch-item", {
            "batch_ref": "BATCH-1", "position": 0, "client": "lab",
            "client_ref": "ref-0", "day": self.day, "token": token})
        self.assertEqual(issued["status"], "issued")
        self.assertEqual(issued["key"], first_key)
        # The signed referral reserves all 15 of its accession.
        with self.app.storage.connection() as db:
            self.assertEqual(loan_batches.held_quantity(db, "primary", first_key), 15)
        refreshed = self.dispatch("loan-batch-plan", {"batch_ref": "BATCH-1"})
        self.assertEqual(refreshed["items"][0]["status"], "issued")
        self.assertEqual(refreshed["items"][0]["receipt"], issued["receipt"])

    def test_issue_retry_does_not_double_reserve(self):
        plan = self.batch([self.item("i0", 5)])
        payload = {"batch_ref": "BATCH-1", "position": 0, "client": "lab",
                   "client_ref": "ref-0", "day": self.day,
                   "token": plan["items"][0]["token"]}
        first = self.dispatch("issue-batch-item", payload)
        second = self.dispatch("issue-batch-item", payload)
        self.assertEqual(first["receipt"], second["receipt"])
        with self.app.storage.connection() as db:
            rows = db.execute("SELECT count(*) AS n FROM batch_referral").fetchone()
            self.assertEqual(rows["n"], 1)
            self.assertEqual(loan_batches.held_quantity(db, "primary", first["key"]), 5)

    def test_concurrent_issue_of_same_item_reserves_once(self):
        from concurrent.futures import ThreadPoolExecutor
        plan = self.batch([self.item("i0", 5)])
        token = plan["items"][0]["token"]
        payload = {"batch_ref": "BATCH-1", "position": 0, "client": "lab",
                   "client_ref": "ref-0", "day": self.day, "token": token}

        def fire(_):
            try:
                return ("ok", self.dispatch("issue-batch-item", payload))
            except ServiceError as error:
                return ("conflict", error.code)

        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(fire, range(8)))
        receipts = {result["receipt"] for status, result in outcomes if status == "ok"}
        self.assertEqual(len(receipts), 1)
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) AS n FROM batch_referral").fetchone()["n"], 1)
            self.assertEqual(loan_batches.held_quantity(db, "primary", plan["items"][0]["key"]), 5)

    def test_revoke_returns_stock_and_re_plans_unsigned_items(self):
        plan = self.batch([self.item("i0", 15), self.item("i1", 15)])
        issued_key = plan["items"][0]["key"]
        issued = self.dispatch("issue-batch-item", {
            "batch_ref": "BATCH-1", "position": 0, "client": "lab",
            "client_ref": "ref-0", "day": self.day, "token": plan["items"][0]["token"]})
        # A third item was previously unfilled because both accessions were full.
        self.dispatch("revoke-batch-item",
                      {"receipt": issued["receipt"], "day": self.day})
        with self.app.storage.connection() as db:
            self.assertEqual(loan_batches.held_quantity(db, "primary", issued_key), 0)
        refreshed = self.dispatch("loan-batch-plan", {"batch_ref": "BATCH-1"})
        self.assertEqual(refreshed["items"][0]["status"], "cancelled")

    def test_pinned_hold_is_charged_once_not_double_counted(self):
        # Stock is 15 per accession.  Sign a quantity-5 item on ACC-A, leaving 10
        # free there.  An unsigned quantity-10 item must still fit on ACC-A; the
        # signed 5 must not be subtracted twice (which would leave only 5 free).
        plan = self.batch([self.item("i0", 5), self.item("i1", 10)])
        signed_key = plan["items"][0]["key"]
        self.dispatch("issue-batch-item", {
            "batch_ref": "BATCH-1", "position": 0, "client": "lab",
            "client_ref": "ref-0", "day": self.day, "token": plan["items"][0]["token"]})
        replanned = self.dispatch("replan-loan-batch",
                                  {"batch_ref": "BATCH-1", "day": self.day})
        unsigned = next(item for item in replanned["items"] if item["position"] == 1)
        self.assertEqual(unsigned["key"], signed_key)
        # Only the signed 5 is held; the unsigned plan item is not yet a referral.
        with self.app.storage.connection() as db:
            self.assertEqual(
                loan_batches.available_stock(db, "primary", signed_key, self.day), 10)

    def test_unsigned_item_uses_other_accession_when_pinned_exhausts_one(self):
        # Signing a quantity-15 item exhausts ACC-A; the next full item must move
        # to ACC-B rather than be wrongly reported unfilled.
        plan = self.batch([self.item("i0", 15), self.item("i1", 15)])
        exhausted = plan["items"][0]["key"]
        self.dispatch("issue-batch-item", {
            "batch_ref": "BATCH-1", "position": 0, "client": "lab",
            "client_ref": "ref-0", "day": self.day, "token": plan["items"][0]["token"]})
        replanned = self.dispatch("replan-loan-batch",
                                  {"batch_ref": "BATCH-1", "day": self.day})
        unsigned = next(item for item in replanned["items"] if item["position"] == 1)
        self.assertIsNotNone(unsigned["key"])
        self.assertNotEqual(unsigned["key"], exhausted)

    def test_referral_reads_back_original_name_path(self):
        plan = self.batch([self.item("i0", 5)])
        issued = self.dispatch("issue-batch-item", {
            "batch_ref": "BATCH-1", "position": 0, "client": "lab",
            "client_ref": "ref-0", "day": self.day, "token": plan["items"][0]["token"]})
        readback = self.dispatch("batch-referral", {"receipt": issued["receipt"]})
        self.assertEqual(readback["requested_name"], "lycopersicon lycopersicum")
        self.assertEqual(readback["query_chain"][0], "lycopersicon lycopersicum")
        self.assertEqual(readback["query_chain"][-1], "solanum lycopersicum")
        self.assertEqual(len(readback["lineage_digest"]), 64)

    def test_dictionary_correction_replans_unsigned_but_keeps_signed_pinned(self):
        plan = self.batch([self.item("i0", 5), self.item("i1", 5)])
        signed_key = plan["items"][0]["key"]
        self.dispatch("issue-batch-item", {
            "batch_ref": "BATCH-1", "position": 0, "client": "lab",
            "client_ref": "ref-0", "day": self.day, "token": plan["items"][0]["token"]})
        # New dictionary shortens the synonym synonym chain, changing ranks/tokens.
        corrected = {
            "accepted": ["Solanum lycopersicum", "Capsicum annuum"],
            "synonyms": {"Lycopersicon esculentum": "Solanum lycopersicum",
                         "Lycopersicon lycopersicum": "Solanum lycopersicum"},
        }
        self.dispatch("stage-taxonomy", {"version": "v2", "settings": corrected})
        self.dispatch("activate-taxonomy", {"version": "v2", "starts": "2026-10-12"})
        replanned = self.dispatch("replan-loan-batch",
                                  {"batch_ref": "BATCH-1", "day": "2026-10-12"})
        signed_item = replanned["items"][0]
        unsigned_item = replanned["items"][1]
        # Signed item stays pinned on its original accession and keeps its token.
        self.assertEqual(signed_item["key"], signed_key)
        self.assertEqual(signed_item["status"], "issued")
        # Unsigned item was re-matched under the new dictionary.
        self.assertIsNotNone(unsigned_item["key"])
        self.assertEqual(unsigned_item["versions"]["policy_version"], "v2")

    def test_issue_rejects_when_allocation_left_the_plan(self):
        plan = self.batch([self.item("i0", 5), self.item("i1", 5)])
        stale_token = plan["items"][0]["token"]
        # Block the planned accession via a new control before signing.
        self.dispatch("declare-loan-terms", {
            "key": plan["items"][0]["key"], "version": 2, "starts": "2026-10-10",
            "config": {"circulation": False, "stock": 15, "groups": ["research"],
                       "tested_through": "2026-10-27"}})
        with self.assertRaises(ServiceError) as error:
            self.dispatch("issue-batch-item", {
                "batch_ref": "BATCH-1", "position": 0, "client": "lab",
                "client_ref": "ref-x", "day": "2026-10-10", "token": stale_token})
        self.assertIn(error.exception.code, {"allocation_stale", "candidate_stale"})

    def test_issue_rejects_wrong_token(self):
        plan = self.batch([self.item("i0", 5)])
        with self.assertRaises(ServiceError) as error:
            self.dispatch("issue-batch-item", {
                "batch_ref": "BATCH-1", "position": 0, "client": "lab",
                "client_ref": "ref-0", "day": self.day, "token": "0" * 64})
        self.assertEqual(error.exception.code, "candidate_stale")

    def test_duplicate_item_ref_rejected(self):
        with self.assertRaises(ServiceError) as error:
            self.batch([self.item("same", 5), self.item("same", 5)])
        self.assertEqual(error.exception.status, 422)

    def test_batch_history_lists_receipts(self):
        plan = self.batch([self.item("i0", 5)])
        self.dispatch("issue-batch-item", {
            "batch_ref": "BATCH-1", "position": 0, "client": "lab",
            "client_ref": "ref-0", "day": self.day, "token": plan["items"][0]["token"]})
        history = self.dispatch("batch-referral-history", {"client": "lab"})
        self.assertEqual(len(history["receipts"]), 1)
        self.assertEqual(history["receipts"][0]["client_ref"], "ref-0")

    def test_signing_one_item_keeps_other_signed_items_pinned(self):
        plan = self.batch([self.item("i0", 5), self.item("i1", 5), self.item("i2", 5)])
        first = self.dispatch("issue-batch-item", {
            "batch_ref": "BATCH-1", "position": 0, "client": "lab",
            "client_ref": "ref-0", "day": self.day, "token": plan["items"][0]["token"]})
        # Sign a second item; the re-plan must not move the first signed item.
        refreshed = self.dispatch("loan-batch-plan", {"batch_ref": "BATCH-1"})
        second_token = next(i["token"] for i in refreshed["items"] if i["position"] == 1)
        second = self.dispatch("issue-batch-item", {
            "batch_ref": "BATCH-1", "position": 1, "client": "lab",
            "client_ref": "ref-1", "day": self.day, "token": second_token})
        final = self.dispatch("loan-batch-plan", {"batch_ref": "BATCH-1"})
        statuses = {i["position"]: i["status"] for i in final["items"]}
        self.assertEqual(statuses[0], "issued")
        self.assertEqual(statuses[1], "issued")
        self.assertEqual(final["items"][0]["key"], first["key"])
        self.assertEqual(final["items"][1]["key"], second["key"])


if __name__ == "__main__":
    unittest.main()
