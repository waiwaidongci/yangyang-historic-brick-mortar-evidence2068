"""Tests for the West Window brick-position recheck order workflow."""
import json
import math
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from service.application import Application
from service.domain import brick_recheck as br
from service.domain import workflow
from service.errors import ServiceError
from service.http_api import ApiServer

from tests.test_selfcheck_west_window import SHELF, WALL, wall_rows

BRICKS = ["B1", "B2", "B3", "B4"]
SPECIMENS = ["W1", "W2", "W3", "W4"]
CANONICAL_FILMS = ([[b] for b in BRICKS]
                   + [[BRICKS[i], BRICKS[j]]
                      for i in range(4) for j in range(i + 1, 4)])
CANONICAL_PAYLOAD = {
    "bricks": BRICKS,
    "specimens": SPECIMENS,
    "overlimit": ["W3"],
    "allowed": {sample: list(BRICKS) for sample in SPECIMENS},
    "films": CANONICAL_FILMS,
    "max_uncovers": 2,
    "max_nights": 1,
}


def canonical_spec(**changes):
    payload = dict(CANONICAL_PAYLOAD)
    payload.update(changes)
    return br.normalize_spec(payload)


def expected_bricks(spec, world):
    over_index = [spec["specimens"].index(sample) for sample in spec["overlimit"]]
    order = {brick: index for index, brick in enumerate(spec["bricks"])}
    return sorted((spec["bricks"][world[i]] for i in over_index),
                  key=lambda brick: order[brick])


def drive_world(app, order_id, spec, world, claim_action="claim-brick-recheck-task",
                reply_action="submit-brick-recheck-reply"):
    """Drive one order along the truthful replies for one complete world."""
    brick_index = {brick: i for i, brick in enumerate(spec["bricks"])}
    while True:
        claimed = app.dispatch(claim_action, {"order_id": order_id,
                                               "claimant": "shift-test"})[0]
        if claimed.get("completed"):
            return claimed["order"]
        task = claimed["task"]
        if task["kind"] == "uncover":
            bi = brick_index[task["brick"]]
            specimen_index = next(i for i, mapped in enumerate(world) if mapped == bi)
            answer = {"specimen": spec["specimens"][specimen_index]}
        else:
            group = {brick_index[brick] for brick in task["group"]}
            over_index = [spec["specimens"].index(sample) for sample in spec["overlimit"]]
            answer = {"positive": any(world[i] in group for i in over_index)}
        reply = app.dispatch(reply_action, {
            "order_id": order_id, "task_id": task["task_id"], "answer": answer})[0]
        view = reply["order"]
        if view["status"] == "completed":
            return view


class PlannerContractTests(unittest.TestCase):
    def test_canonical_example_frontier_and_selected_numbers(self):
        planned = br.plan_recheck(canonical_spec(order_id="canonical"))
        self.assertEqual(planned["worlds"], 24)
        metrics = planned["metrics"]
        # Default selector prioritizes the irreversible joint damage.
        self.assertEqual(metrics["worst_case_joints"], 1)
        self.assertEqual(metrics["expected_nights"], 1.0)
        self.assertEqual(metrics["expected_nights_ratio"], [1, 1])
        self.assertEqual(metrics["worst_case_nights"], 1)
        points = {(item["worst_case_joints"], item["expected_nights"]): item["selected"]
                  for item in planned["frontier"]}
        self.assertIn((1, 1.0), points)
        self.assertIn((2, 0.5), points)
        self.assertTrue(points[(1, 1.0)])
        self.assertFalse(points[(2, 0.5)])

    def test_nights_first_selector_picks_the_fractional_tradeoff(self):
        spec = canonical_spec(order_id="canonical", selection="nights-first")
        planned = br.plan_recheck(spec)
        self.assertEqual(planned["metrics"]["worst_case_joints"], 2)
        self.assertEqual(planned["metrics"]["expected_nights"], 0.5)
        self.assertEqual(planned["metrics"]["expected_nights_ratio"], [1, 2])

    def test_pareto_frontier_has_no_dominated_points(self):
        planned = br.plan_recheck(canonical_spec())
        points = [(item["worst_case_joints"], item["expected_nights"])
                  for item in planned["frontier"]]
        for earlier in points:
            for later in points:
                if earlier == later:
                    continue
                self.assertFalse(earlier[0] <= later[0] and earlier[1] <= later[1]
                                 and (earlier[0] < later[0] or earlier[1] < later[1]),
                                 f"{earlier} dominates {later}")

    def test_infeasible_budget_returns_no_plan(self):
        spec = canonical_spec(order_id="bad", max_uncovers=1, max_nights=0,
                              films=[[brick] for brick in BRICKS])
        self.assertIsNone(br.plan_recheck(spec))
        spec_zero = canonical_spec(order_id="bad0", max_uncovers=0, max_nights=0)
        self.assertIsNone(br.plan_recheck(spec_zero))

    def test_registration_that_uniquely_fixes_the_answer_needs_no_tasks(self):
        spec = br.normalize_spec({
            "bricks": ["B1", "B2", "B3"],
            "specimens": ["O", "X", "Y"],
            "overlimit": ["O"],
            "allowed": {"O": ["B1", "B2"], "X": ["B1"], "Y": ["B2", "B3"]},
            "max_uncovers": 3, "max_nights": 1})
        self.assertEqual(br.enumerate_worlds(spec), [(1, 0, 2)])
        planned = br.plan_recheck(spec)
        self.assertEqual(planned["tree"]["kind"], "leaf")
        self.assertEqual(planned["tree"]["bricks"], ["B2"])
        self.assertEqual(planned["metrics"]["worst_case_joints"], 0)
        self.assertEqual(planned["metrics"]["expected_nights"], 0.0)


class OrderWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "recheck.sqlite3"
        self.app = Application(self.db, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)

    def call(self, action, data):
        return self.app.dispatch(action, data)[0]

    def open_canonical(self, order_id="order-1", **changes):
        payload = dict(CANONICAL_PAYLOAD, order_id=order_id)
        payload.update(changes)
        return self.call("open-brick-recheck-order", payload)

    def test_all_24_worlds_complete_correctly_with_damage_first_plan(self):
        spec = canonical_spec(order_id="all")
        worlds = br.enumerate_worlds(spec)
        joint_counts, night_counts = {}, {}
        for index, world in enumerate(worlds):
            order_id = f"world-{index:02d}"
            opened = self.open_canonical(order_id)
            self.assertEqual(opened["status"], "open")
            view = drive_world(self.app, order_id, spec, world)
            self.assertEqual(view["overlimit_bricks"], expected_bricks(spec, world))
            self.assertLessEqual(view["joints_spent"],
                                 opened["metrics"]["worst_case_joints"])
            self.assertLessEqual(view["nights_spent"],
                                 opened["metrics"]["worst_case_nights"])
            self.assertTrue(view["fulfillment"]["promise_kept"])
            joint_counts[view["joints_spent"]] = joint_counts.get(view["joints_spent"], 0) + 1
            night_counts[view["nights_spent"]] = night_counts.get(view["nights_spent"], 0) + 1
        # The selected damage-first tree always uses one pair film + one uncover.
        self.assertEqual(night_counts, {1: 24})
        self.assertEqual(joint_counts, {1: 24})

    def test_all_worlds_with_nights_first_plan_reach_promised_metrics(self):
        spec = canonical_spec(order_id="nights", selection="nights-first")
        worlds = br.enumerate_worlds(spec)
        for index, world in enumerate(worlds):
            order_id = f"night-world-{index:02d}"
            opened = self.call("open-brick-recheck-order",
                               dict(CANONICAL_PAYLOAD, order_id=order_id,
                                    selection="nights-first"))
            view = drive_world(self.app, order_id, spec, world)
            self.assertEqual(view["overlimit_bricks"], expected_bricks(spec, world))
            self.assertLessEqual(view["joints_spent"], 2)
            self.assertLessEqual(view["nights_spent"], 1)
            self.assertTrue(view["fulfillment"]["within_budgets"])

    def test_readback_matches_belief_after_each_reply(self):
        order_id = "readback-1"
        opened = self.open_canonical(order_id)
        spec = canonical_spec(order_id=order_id)
        world = (0, 1, 2, 3)  # W3 (over) at B3
        brick_index = {brick: i for i, brick in enumerate(BRICKS)}
        for _ in range(6):
            claim = self.call("claim-brick-recheck-task", {"order_id": order_id})
            if claim.get("completed"):
                break
            task = claim["task"]
            if task["kind"] == "uncover":
                bi = brick_index[task["brick"]]
                si = next(i for i, mapped in enumerate(world) if mapped == bi)
                answer = {"specimen": SPECIMENS[si]}
            else:
                group = {brick_index[b] for b in task["group"]}
                answer = {"positive": world[2] in group}
            reply = self.call("submit-brick-recheck-reply",
                              {"order_id": order_id, "task_id": task["task_id"],
                               "answer": answer})
            view = reply["order"]
            belief = br.belief_from_tasks(spec, view["tasks"])
            status = br.brick_status(spec, belief)
            self.assertEqual(view["confirmed_overlimit_bricks"], status["over"])
            self.assertEqual(view["ambiguous_bricks"], status["unknown"])
            self.assertEqual(view["ruled_out_bricks"], status["clear"])
            if view["status"] == "completed":
                self.assertEqual(view["overlimit_bricks"], ["B3"])
                break
        final = self.call("read-brick-recheck-order", {"order_id": order_id})
        self.assertEqual(final["status"], "completed")
        self.assertEqual(final["overlimit_bricks"], ["B3"])

    def test_concurrent_claims_share_one_task_and_retry_does_not_charge(self):
        order_id = "concurrent-1"
        self.open_canonical(order_id)
        from threading import Barrier
        gate = Barrier(2)

        def claim(who):
            gate.wait()
            return self.app.dispatch("claim-brick-recheck-task",
                                     {"order_id": order_id, "claimant": who})[0]

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(claim, "shift-A")
            second = pool.submit(claim, "shift-B")
            a, b = first.result(), second.result()
        self.assertEqual(a["task_id"], b["task_id"])
        self.assertEqual(a["kind"], "film")  # default damage-first root is a roll
        view = self.call("read-brick-recheck-order", {"order_id": order_id})
        self.assertEqual(len(view["tasks"]), 1)
        self.assertEqual(view["nights_spent"], 1)
        self.assertEqual(view["joints_spent"], 0)

        retry = self.call("claim-brick-recheck-task", {"order_id": order_id})
        self.assertEqual(retry["task_id"], a["task_id"])
        self.assertTrue(retry["already_claimed"])
        view = self.call("read-brick-recheck-order", {"order_id": order_id})
        self.assertEqual(len(view["tasks"]), 1)
        self.assertEqual(view["nights_spent"], 1)

    def test_restart_recovers_spent_costs_and_pending_reply(self):
        order_id = "recovery-1"
        self.open_canonical(order_id)
        claim = self.call("claim-brick-recheck-task", {"order_id": order_id,
                                                        "claimant": "shift-A"})
        pending_id = claim["task_id"]
        # Simulate process interruption: a brand-new Application on the same DB.
        restarted = Application(self.db, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)
        recovered = restarted.dispatch("read-brick-recheck-order",
                                       {"order_id": order_id})[0]
        self.assertEqual(recovered["current_task"]["task_id"], pending_id)
        self.assertEqual(recovered["nights_spent"] + recovered["joints_spent"], 1)
        self.assertIsNone(recovered["current_task"]["reply"])
        # The unanswered roll still accepts its original reply.
        task = recovered["current_task"]
        reply = restarted.dispatch("submit-brick-recheck-reply", {
            "order_id": order_id, "task_id": pending_id,
            "answer": {"positive": True}})[0]
        # The answered roll is closed; the next task is only issued on claim.
        self.assertIsNone(reply["order"]["current_task"])
        self.assertEqual(reply["order"]["next_task"]["kind"], "uncover")
        self.assertEqual(reply["order"]["nights_spent"], 1)

    def test_reply_retry_is_idempotent_and_conflicting_reply_rejected(self):
        order_id = "reply-idem-1"
        self.open_canonical(order_id)
        claim = self.call("claim-brick-recheck-task", {"order_id": order_id})
        task_id = claim["task_id"]
        body = {"order_id": order_id, "task_id": task_id,
                "answer": {"positive": True}}
        first = self.call("submit-brick-recheck-reply", body)
        self.assertFalse(first["replayed"])
        second = self.call("submit-brick-recheck-reply", body)
        self.assertTrue(second["replayed"])
        with self.assertRaises(ServiceError) as caught:
            self.call("submit-brick-recheck-reply",
                      {"order_id": order_id, "task_id": task_id,
                       "answer": {"positive": False}})
        self.assertEqual(caught.exception.code, "reply_conflict")

    def test_infeasible_order_is_refused_and_creates_nothing(self):
        with self.assertRaises(ServiceError) as caught:
            self.call("open-brick-recheck-order",
                      dict(CANONICAL_PAYLOAD, order_id="impossible",
                           max_uncovers=1, max_nights=0,
                           films=[[brick] for brick in BRICKS]))
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, "brick_recheck_infeasible")
        listing = self.call("list-brick-recheck-orders", {})
        self.assertEqual(listing["orders"], [])
        with self.assertRaises(ServiceError) as missing:
            self.call("read-brick-recheck-order", {"order_id": "impossible"})
        self.assertEqual(missing.exception.code, "brick_recheck_order_unknown")

    def test_alternative_action_names_and_field_spellings_share_contract(self):
        payload = {
            "order_no": "alias-1",
            "positions": ["P1", "P2"],
            "samples": ["S1", "S2"],
            "over_limit_specimens": ["S1"],
            "possible": {"S1": ["P1", "P2"], "S2": ["P1", "P2"]},
            "rolls": [{"id": "roll-p1", "positions": ["P1"]},
                      {"id": "roll-p2", "positions": ["P2"]}],
            "max_uncover": 1,
            "max_wait_nights": 1,
        }
        opened = self.call("open-brick-position-recheck-order", payload)
        self.assertEqual(opened["order_id"], "alias-1")
        self.assertEqual(opened["metrics"]["worst_case_joints"], 0)
        self.assertEqual(opened["metrics"]["expected_nights"], 1.0)
        read = self.call("get-brick-recheck-order", {"order_id": "alias-1"})
        self.assertEqual(read["bricks"], ["P1", "P2"])
        claim = self.call("claim-brick-position-task", {"order_id": "alias-1"})
        self.assertEqual(claim["kind"], "film")
        view = drive_world(self.app, "alias-1", br.normalize_spec(payload),
                           (1, 0),  # S1 (over) -> P2
                           claim_action="claim-brick-position-task",
                           reply_action="reply-recheck-task")
        self.assertEqual(view["overlimit_bricks"], ["P2"])

    def test_thirty_order_reads_p95_under_150_ms(self):
        order_id = "perf-read-1"
        self.open_canonical(order_id)
        payload = {"order_id": order_id}
        for _ in range(5):
            self.call("read-brick-recheck-order", payload)
        elapsed = []
        for _ in range(30):
            started = time.perf_counter()
            self.call("read-brick-recheck-order", payload)
            elapsed.append((time.perf_counter() - started) * 1000.0)
        elapsed.sort()
        p95 = elapsed[math.ceil(0.95 * 30) - 1]
        self.assertLess(p95, 150.0, f"P95 order read was {p95:.2f} ms")

    def test_multiple_overlimit_specimens_with_registration_constraints(self):
        payload = {
            "order_id": "multi-over",
            "bricks": ["B1", "B2", "B3"],
            "specimens": ["S1", "S2", "S3"],
            "overlimit": ["S1", "S2"],
            "allowed": {"S1": ["B1", "B2"], "S2": ["B2", "B3"],
                        "S3": ["B1", "B2", "B3"]},
            "max_uncovers": 3, "max_nights": 0,
        }
        spec = br.normalize_spec(payload)
        worlds = br.enumerate_worlds(spec)
        self.assertEqual(len(worlds), 3)
        opened = self.call("open-brick-recheck-order", payload)
        # Brick B2 is the registration's pivot: the specimen found there maps
        # each of the three worlds to a distinct over-limit brick set.
        self.assertEqual(opened["metrics"]["worst_case_joints"], 1)
        for index, world in enumerate(worlds):
            oid = f"multi-{index}"
            self.call("open-brick-recheck-order", dict(payload, order_id=oid))
            view = drive_world(self.app, oid, spec, world)
            self.assertEqual(view["overlimit_bricks"], expected_bricks(spec, world))
            self.assertTrue(view["fulfillment"]["promise_kept"])

    def test_registration_forced_order_completes_without_tasks(self):
        payload = {
            "order_id": "forced-1",
            "bricks": ["B1", "B2", "B3"],
            "specimens": ["O", "X", "Y"],
            "overlimit": ["O"],
            "allowed": {"O": ["B1", "B2"], "X": ["B1"], "Y": ["B2", "B3"]},
            "max_uncovers": 3, "max_nights": 1,
        }
        view = self.call("open-brick-recheck-order", payload)
        self.assertEqual(view["status"], "completed")
        self.assertEqual(view["overlimit_bricks"], ["B2"])
        self.assertEqual(view["tasks"], [])
        self.assertEqual(view["joints_spent"], 0)
        self.assertEqual(view["nights_spent"], 0)
        claim = self.call("claim-brick-recheck-task", {"order_id": "forced-1"})
        self.assertTrue(claim["completed"])

    def test_open_order_directly_links_west_window_verification(self):
        self.app.dispatch("open-evidence-shelf", {"shelf": SHELF, "clock": 10})
        self.app.dispatch("stage-mortar-lab-bundle", {
            "shelf": SHELF, "edition": "e1", "expected_generation": 0,
            "rows": wall_rows(True)})
        self.app.dispatch("publish-mortar-lab-bundle",
                          {"shelf": SHELF, "edition": "e1", "expected_generation": 0})
        payload = {
            "order_id": "linked-west",
            "shelf": SHELF,
            "site": WALL["site"], "panel": WALL["panel"],
            "recipe": WALL["recipe"], "campaign": WALL["campaign"],
            "method": WALL["method"], "day": 28,
            "bricks": BRICKS,
            "films": CANONICAL_FILMS,
            "max_uncovers": 2, "max_nights": 1,
        }
        opened = self.call("open-brick-recheck-order", payload)
        self.assertEqual(opened["specimens"], ["W01", "W02", "W03", "W04"])
        self.assertEqual(opened["overlimit_specimens"], ["W03"])
        self.assertEqual(opened["metrics"]["worst_case_joints"], 1)
        # The linked order is immediately claimable and its first task is valid.
        claim = self.call("claim-brick-recheck-task", {"order_id": "linked-west"})
        self.assertIn(claim["kind"], ("uncover", "film"))


class BrickRecheckHttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.app = Application(Path(self.temp.name) / "http.sqlite3",
                               workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)
        self.server = ApiServer(("127.0.0.1", 0), self.app)
        self.addCleanup(self.server.server_close)
        self.thread = Thread(target=self.server.serve_forever,
                             kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.thread.join, 2)

    def post(self, action, body):
        conn = HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(conn.close)
        raw = json.dumps(body).encode("utf-8")
        conn.request("POST", f"/v1/actions/{action}", raw,
                     {"Content-Type": "application/json", "Content-Length": str(len(raw))})
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    def test_http_alias_open_claim_and_read(self):
        status, body = self.post("open-brick-recheck-order",
                                 dict(CANONICAL_PAYLOAD, order_id="http-1"))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["result"]["order_id"], "http-1")
        status, body = self.post("claim-brick-recheck-task", {"order_id": "http-1"})
        self.assertEqual(status, 200, body)
        task_id = body["result"]["task_id"]
        self.assertTrue(task_id)
        kind = body["result"]["kind"]
        if kind == "film":
            answer = {"positive": True}
        else:
            answer = {"specimen": SPECIMENS[0]}
        status, body = self.post("submit-brick-recheck-reply",
                                 {"order_id": "http-1", "task_id": task_id,
                                  "answer": answer})
        self.assertEqual(status, 200, body)
        status, body = self.post("read-brick-recheck-order", {"order_id": "http-1"})
        self.assertEqual(status, 200)
        self.assertIn("confirmed_overlimit_bricks", body["result"])


if __name__ == "__main__":
    unittest.main()
