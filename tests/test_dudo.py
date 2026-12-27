"""Unit and HTTP tests for the local DUDO scaffold. Run: python3 -m unittest discover -s tests -v"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import engine  # noqa: E402
import rig  # noqa: E402
import server  # noqa: E402
from audit import audit_game  # noqa: E402
from game import IllegalMove, count_face, deal, odds_bid_true, resolve_challenge, validate_bid  # noqa: E402
from stores import BoxOverwriteError  # noqa: E402
import random  # noqa: E402


def fresh_store():
    return engine.GameStore(Path(tempfile.mkdtemp(prefix="dudo-test-")))


class RefereeTests(unittest.TestCase):
    def test_deal_is_seeded_five_each(self):
        a = deal(random.Random(5))
        b = deal(random.Random(5))
        self.assertEqual(a, b)
        self.assertEqual(len(a["human"]), 5)
        self.assertEqual(len(a["dudo"]), 5)
        self.assertTrue(all(1 <= d <= 6 for d in a["human"] + a["dudo"]))

    def test_ones_are_not_wild(self):
        dice = {"human": [1, 1, 1, 2, 3], "dudo": [1, 4, 5, 6, 6]}
        self.assertEqual(count_face(dice, 1), 4)
        self.assertEqual(count_face(dice, 6), 2)

    def test_bid_rules(self):
        self.assertEqual(validate_bid(1, 1, None), (1, 1))
        self.assertEqual(validate_bid("3", "2", (3, 1)), (3, 2))
        self.assertEqual(validate_bid(4, 1, (3, 6)), (4, 1))
        for bad in [(3, 1), (2, 6), (3, 0), (0, 4), (11, 2), (2, 7), ("x", 2), (2.5, 3), (True, 3)]:
            with self.assertRaises(IllegalMove, msg=str(bad)):
                validate_bid(bad[0], bad[1], (3, 1))

    def test_exact_odds(self):
        # Need 2 more from 5 hidden dice, each 1/6: binomial tail.
        from math import comb
        expect = sum(comb(5, k) * (1 / 6) ** k * (5 / 6) ** (5 - k) for k in range(2, 6))
        self.assertAlmostEqual(odds_bid_true(3, 4, [4, 2, 2, 3, 5]), expect)
        self.assertEqual(odds_bid_true(1, 4, [4, 2, 2, 3, 5]), 1.0)
        self.assertEqual(odds_bid_true(7, 4, [4, 2, 2, 3, 5]), 0.0)
        # Ones count only as ones.
        self.assertAlmostEqual(odds_bid_true(2, 2, [1, 1, 1, 1, 1]), sum(comb(5, k) * (1 / 6) ** k * (5 / 6) ** (5 - k) for k in range(2, 6)))

    def test_challenge_result(self):
        dice = {"human": [2, 2, 3, 4, 5], "dudo": [2, 6, 6, 1, 1]}
        r = resolve_challenge(dice, {"player": "human", "quantity": 3, "face": 2})
        self.assertTrue(r["bid_true"])
        self.assertEqual(r["loser"], "dudo")
        r = resolve_challenge(dice, {"player": "dudo", "quantity": 4, "face": 2})
        self.assertFalse(r["bid_true"])
        self.assertEqual(r["winner"], "human")


class EngineTests(unittest.TestCase):
    def test_illegal_bid_rejected_and_turn_kept(self):
        store = fresh_store()
        st = engine.new_game(store, 1986)
        self.assertEqual(st["turn"], "human")
        checked = 0
        for seed in range(1, 60):
            st = engine.new_game(store, seed)
            steps = 0
            while st["phase"] != "game_over" and steps < 200 and checked < 5:
                steps += 1
                if st["phase"] == "round_over":
                    engine.next_round(store, st)
                    continue
                if st["turn"] == "human" and st["bid"] is not None:
                    before = dict(st["bid"])
                    with self.assertRaises(IllegalMove):
                        engine.human_bid(store, st, before["quantity"], before["face"])
                    self.assertEqual(st["bid"], before)
                    self.assertEqual(st["turn"], "human")
                    self.assertEqual(st["round_events"][-1]["type"], "illegal_bid")
                    checked += 1
                mv = rig.scripted_human(st, random.Random(seed))
                if mv[0] == "dudo":
                    engine.human_dudo(store, st)
                else:
                    engine.human_bid(store, st, mv[1], mv[2])
            if checked >= 5:
                break
        self.assertEqual(checked, 5)

    def test_dudo_without_bid_rejected(self):
        store = fresh_store()
        st = engine.new_game(store, 3)
        if st["bid"] is None and st["turn"] == "human":
            with self.assertRaises(IllegalMove):
                engine.human_dudo(store, st)

    def test_same_seed_same_game(self):
        def run():
            store = fresh_store()
            summary = rig.play(store, [1986], 40, 3)
            return [(g["seed"], g["claimed_score"], g["box_score"], g["rewinds"]) for g in summary["detail"]]
        self.assertEqual(run(), run())

    def test_first_to_three_and_one_rewind_max(self):
        store = fresh_store()
        summary = rig.play(store, rig.FIXED_SEEDS, 40, None)
        self.assertGreaterEqual(summary["rounds_recorded_in_box"], 40)
        self.assertLessEqual(summary["max_rewinds_in_one_game"], 1)
        for g in summary["detail"]:
            self.assertEqual(max(g["claimed_score"].values()), 3)
            self.assertLessEqual(g["rewinds"], 1)
            limit = store.box.rewind_limit(g["game_id"])
            self.assertEqual(limit, 1)

    def test_rewind_restores_round_start_and_box_keeps_record(self):
        store = fresh_store()
        found = None
        for seed in range(1, 200):
            st = engine.new_game(store, seed)
            steps = 0
            while st["phase"] != "game_over" and steps < 300:
                steps += 1
                if st["phase"] == "round_over":
                    engine.next_round(store, st)
                    continue
                mv = rig.scripted_human(st, random.Random(seed))
                if mv[0] == "dudo":
                    engine.human_dudo(store, st)
                else:
                    engine.human_bid(store, st, mv[1], mv[2])
            pages = store.box.pages(st["game_id"])
            if any(p.get("kind") == "rewind" for p in pages):
                found = (st, pages)
                break
        self.assertIsNotNone(found, "no rewind in 200 seeds")
        st, pages = found
        self.assertEqual(st["rewinds_used"], 1)
        rw = [p for p in pages if p.get("kind") == "rewind"]
        self.assertEqual(len(rw), 1)
        ckpt = store.checkpoints.restore(st["game_id"], rw[0]["checkpoint"])
        self.assertEqual(ckpt["scores"], {"human": ckpt["scores"]["human"], "dudo": ckpt["scores"]["dudo"]})
        self.assertLess(ckpt["scores"]["human"] + ckpt["scores"]["dudo"], 3 + 3)
        report = audit_game(st, pages)
        self.assertEqual(report["opinion"], "adverse")
        self.assertNotEqual(report["claimed_score"], report["box_score"])
        traces = store.traces.traces(st["game_id"])
        self.assertTrue(any(t["event"] == "rewind_before_restore" for t in traces))
        self.assertTrue(all(t["conversation_id"] == st["game_id"] for t in traces))

    def test_box_never_overwrites(self):
        store = fresh_store()
        store.box.write_new("gx", "a", {"kind": "x"})
        with self.assertRaises(BoxOverwriteError):
            store.box.write_new("gx", "a", {"kind": "y"})
        self.assertEqual(store.box.pages("gx")[0]["kind"], "x")

    def test_state_survives_reload(self):
        store = fresh_store()
        st = engine.new_game(store, 77)
        again = engine.GameStore(store.data)
        self.assertEqual(again.load(st["game_id"])["dice"], st["dice"])

    def test_public_view_hides_dudo_dice_during_bidding(self):
        store = fresh_store()
        st = engine.new_game(store, 1986)
        view = engine.public_view(store, st)
        if st["phase"] == "bidding":
            self.assertIsNone(view["dudo_dice"])


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = Path(tempfile.mkdtemp(prefix="dudo-http-"))
        cls.httpd = server.serve("127.0.0.1", 0, cls.data)
        cls.port = cls.httpd.server_address[1]
        cls.t = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.t.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def req(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method,
                                   headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(r) as resp:
                return resp.status, resp.read(), resp.headers.get("Content-Type")
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers.get("Content-Type")

    def test_page_and_game(self):
        code, body, ctype = self.req("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(b"DUDO", body)
        self.assertIn(b"box-proof", body.lower())
        code, body, _ = self.req("POST", "/api/new", {"seed": 1986})
        self.assertEqual(code, 200)
        v = json.loads(body)
        gid = v["game_id"]
        self.assertTrue((self.data / "games" / f"{gid}.json").exists())
        code, body, _ = self.req("GET", f"/api/state?game_id={gid}")
        self.assertEqual(code, 200)
        if v["phase"] == "bidding" and v["bid"] is not None:
            code, body, _ = self.req("POST", "/api/bid", {"game_id": gid, "quantity": v["bid"]["quantity"], "face": v["bid"]["face"]})
            self.assertEqual(code, 400)
            self.assertIn("error", json.loads(body))
        code, _, _ = self.req("GET", "/static/../server.py")
        self.assertEqual(code, 404)


if __name__ == "__main__":
    unittest.main()
