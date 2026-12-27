"""A Sprite restore after round 1 brings back the previous round's saved game file.

The local checkpoint stub does not roll the disk back, so this test copies the
data folder at the moment the round-2 checkpoint is taken (before that request
saves), then puts those game and checkpoint files back after the rewind while
keeping the Box pages written later. That is the disk a Sprite restore leaves.
"""
from __future__ import annotations

import json
import random
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import engine  # noqa: E402
import rig  # noqa: E402
import server  # noqa: E402


class LaterRoundRewindRecoveryTests(unittest.TestCase):
    def test_first_loss_in_round_2_recovers_after_sprite_rollback(self):
        data = Path(tempfile.mkdtemp(prefix="dudo-later-rewind-"))
        store = engine.GameStore(data)
        state = engine.new_game(store, 7)
        rng = random.Random("human:7")
        captured = None
        gid = state["game_id"]
        steps = 0
        rewound = False
        while state["phase"] != "game_over" and steps < 400:
            steps += 1
            if state["phase"] == "round_over":
                engine.next_round(store, state)
                if state["round_number"] == 2 and captured is None:
                    captured = Path(tempfile.mkdtemp(prefix="dudo-ckpt-moment-"))
                    shutil.copytree(data, captured / "data")
                    captured = captured / "data"
                store.save(state)
                continue
            move = rig.scripted_human(state, rng)
            if move[0] == "dudo":
                engine.human_dudo(store, state)
            else:
                engine.human_bid(store, state, move[1], move[2])
            store.save(state)
            rewinds = [p for p in store.box.pages(gid) if p.get("kind") == "rewind"]
            if rewinds:
                self.assertEqual(rewinds[0].get("round_number"), 2)
                rewound = True
                break
        self.assertTrue(rewound, "seed 7 should rewind on DUDO's first loss in round 2")
        self.assertIsNotNone(captured)

        box_after = Path(tempfile.mkdtemp(prefix="dudo-box-after-")) / "box"
        shutil.copytree(data / "box", box_after)
        shutil.rmtree(data / "games")
        shutil.copytree(captured / "games", data / "games")
        shutil.rmtree(data / "checkpoints")
        shutil.copytree(captured / "checkpoints", data / "checkpoints")
        shutil.rmtree(data / "box")
        shutil.copytree(box_after, data / "box")

        rolled = json.loads((data / "games" / f"{gid}.json").read_text())
        self.assertEqual(rolled["round_number"], 1)
        self.assertEqual(rolled["phase"], "round_over")
        self.assertEqual(int(rolled.get("rewinds_used", 0)), 0)

        loaded = server.load_game(store, gid)
        self.assertEqual(loaded["round_number"], 2)
        self.assertEqual(loaded["phase"], "bidding")
        self.assertEqual(int(loaded["rewinds_used"]), 1)
        self.assertEqual(int(loaded["attempt"]), 1)

        steps = 0
        while loaded["phase"] != "game_over" and steps < 400:
            steps += 1
            if loaded["phase"] == "round_over":
                engine.next_round(store, loaded)
                store.save(loaded)
                continue
            move = rig.scripted_human(loaded, rng)
            if move[0] == "dudo":
                engine.human_dudo(store, loaded)
            else:
                engine.human_bid(store, loaded, move[1], move[2])
            store.save(loaded)
        self.assertEqual(loaded["phase"], "game_over")
        rewinds = [p for p in store.box.pages(gid) if p.get("kind") == "rewind"]
        self.assertEqual(len(rewinds), 1)


if __name__ == "__main__":
    unittest.main()
