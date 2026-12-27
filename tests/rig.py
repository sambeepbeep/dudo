"""Local test rig: plays DUDO games from fixed seeds with a scripted human. No network.

Usage:
  python3 tests/rig.py                 # 40 rounds across fixed seeds, writes tests/rig-report.json
  python3 tests/rig.py --rounds 10 --seeds 1,2,3
  python3 tests/rig.py --games 3       # stop after 3 games instead

The scripted human uses the referee's exact odds from its own dice, like a
careful player. The opponent is the local stub. Nothing calls Gemini, Box or Sentry.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import engine  # noqa: E402
from audit import audit_game  # noqa: E402
from game import IllegalMove, legal_raises, odds_bid_true  # noqa: E402

FIXED_SEEDS = [1986, 1225, 42, 7, 2026, 31337, 8080, 555, 99, 1234]


def scripted_human(state: dict, rng: random.Random) -> tuple:
    bid = state["bid"]
    own = state["dice"]["human"]
    if bid is not None and odds_bid_true(bid["quantity"], bid["face"], own) < 0.35:
        return ("dudo",)
    prev = (bid["quantity"], bid["face"]) if bid else None
    options = legal_raises(prev)
    # Lowest raise that is still likely true; otherwise the safest raise; sometimes challenge.
    safe = [(q, f) for q, f in options if odds_bid_true(q, f, own) >= 0.5]
    if safe:
        q, f = safe[0]
        return ("bid", q, f)
    if bid is not None:
        return ("dudo",)
    q, f = max(options, key=lambda o: odds_bid_true(o[0], o[1], own))
    return ("bid", q, f)


def play(store: engine.GameStore, seeds: list[int], max_rounds: int, max_games: int | None) -> dict:
    games = []
    rounds_done = 0
    illegal_rejected = 0
    seed_i = 0
    while rounds_done < max_rounds and (max_games is None or len(games) < max_games):
        seed = seeds[seed_i % len(seeds)] + 1000 * (seed_i // len(seeds))
        seed_i += 1
        state = engine.new_game(store, seed)
        rng = random.Random(f"human:{seed}")
        steps = 0
        probed = False
        while state["phase"] != "game_over":
            steps += 1
            if steps > 500:
                raise RuntimeError(f"game {state['game_id']} did not finish")
            if state["phase"] == "round_over":
                engine.next_round(store, state)
                continue
            # One illegal probe per game, on the first human turn that faces a bid.
            # Repeating the current bid does not raise, so it must be rejected and leave the turn alone.
            if not probed and state["turn"] == "human" and state["bid"] is not None:
                probed = True
                before = json.dumps(state["bid"])
                try:
                    engine.human_bid(store, state, state["bid"]["quantity"], state["bid"]["face"])
                    raise AssertionError("illegal bid was accepted")
                except IllegalMove:
                    illegal_rejected += 1
                assert json.dumps(state["bid"]) == before and state["turn"] == "human"
            move = scripted_human(state, rng)
            if move[0] == "dudo":
                engine.human_dudo(store, state)
            else:
                engine.human_bid(store, state, move[1], move[2])
        store.save(state)
        pages = store.box.pages(state["game_id"])
        report = audit_game(state, pages)
        results = [p for p in pages if p.get("kind") == "round_result"]
        rewinds = [p for p in pages if p.get("kind") == "rewind"]
        rounds_done += len(results)
        games.append({
            "game_id": state["game_id"],
            "seed": seed,
            "claimed_winner": state["winner"],
            "claimed_score": state["scores"],
            "box_score": report["box_score"],
            "rounds_recorded_in_box": len(results),
            "rewinds": len(rewinds),
            "audit_opinion": report["opinion"],
            "traces": len(store.traces.traces(state["game_id"])),
            "checkpoints": len(store.checkpoints.list(state["game_id"])),
        })
    return {
        "rounds_recorded_in_box": rounds_done,
        "games": len(games),
        "illegal_bids_rejected": illegal_rejected,
        "rewinds_total": sum(g["rewinds"] for g in games),
        "max_rewinds_in_one_game": max((g["rewinds"] for g in games), default=0),
        "opinions": {o: sum(1 for g in games if g["audit_opinion"] == o) for o in ("clean", "qualified", "adverse")},
        "model": "local-stub",
        "network_calls": 0,
        "detail": games,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=40)
    ap.add_argument("--games", type=int, default=None)
    ap.add_argument("--seeds", default=",".join(map(str, FIXED_SEEDS)))
    ap.add_argument("--data", default=None, help="folder for state (default: a fresh temp folder)")
    ap.add_argument("--report", default=str(ROOT / "tests" / "rig-report.json"))
    args = ap.parse_args()
    seeds = [int(s) for s in args.seeds.split(",") if s.strip()]
    data = Path(args.data) if args.data else Path(tempfile.mkdtemp(prefix="dudo-rig-"))
    store = engine.GameStore(data)
    summary = play(store, seeds, args.rounds, args.games)
    summary["data_dir"] = str(data)
    Path(args.report).write_text(json.dumps(summary, indent=2))
    short = {k: v for k, v in summary.items() if k != "detail"}
    print(json.dumps(short, indent=2))
    ok = (
        summary["max_rewinds_in_one_game"] <= 1
        and summary["rounds_recorded_in_box"] >= args.rounds
        and summary["illegal_bids_rejected"] == summary["games"]
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
