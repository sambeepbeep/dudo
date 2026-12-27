"""Game engine: one game of DUDO, state on disk, referee in code, stub opponent."""
from __future__ import annotations

import copy
import json
import os
import random
import time
import uuid
from pathlib import Path

import opponent
from audit import audit_game
from game import (
    ROUNDS_TO_WIN,
    IllegalMove,
    deal,
    other,
    resolve_challenge,
    validate_bid,
)
import telemetry
from stores import BoxOverwriteError, make_box, make_checkpoints, make_traces

DATA = Path(__file__).resolve().parent / "data"
REWIND_LIMIT = 1


class GameStore:
    def __init__(self, data_dir: Path | None = None):
        self.data = Path(data_dir) if data_dir else DATA
        self.games = self.data / "games"
        self.games.mkdir(parents=True, exist_ok=True)
        # Each factory returns the offline stub unless its live env var is set.
        self.checkpoints = make_checkpoints(self.data)
        self.box = make_box(self.data)
        self.traces = make_traces(self.data)

    def path(self, game_id: str) -> Path:
        if not game_id or not all(c.isalnum() or c == "-" for c in game_id):
            raise KeyError(game_id)
        return self.games / f"{game_id}.json"

    def save(self, state: dict) -> None:
        path = self.path(state["game_id"])
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
        os.replace(tmp, path)

    def load(self, game_id: str) -> dict:
        path = self.path(game_id)
        if path.exists():
            state = json.loads(path.read_text())
            # A later-round Sprite restore brings back the previous round's save,
            # so the game file exists again. If the newest snapshot is from a later
            # round than that save and Box holds more rewind pages than the save
            # counted, the restore was DUDO's rewind and recovery was skipped.
            if self._later_round_rewind_pending(game_id, state):
                recovered = self._recover_from_checkpoint(game_id)
                if recovered is not None:
                    return recovered
            return state
        # A Sprite checkpoint restore rolls the disk back to the round-start
        # checkpoint and restarts the VM, before the game file (saved after the
        # checkpoint) exists again. Rebuild the state from that snapshot.
        recovered = self._recover_from_checkpoint(game_id)
        if recovered is None:
            raise KeyError(game_id)
        return recovered

    def _later_round_rewind_pending(self, game_id: str, state: dict) -> bool:
        folder = self.data / "checkpoints" / game_id
        snaps = sorted(folder.glob("ckpt-*.json")) if folder.exists() else []
        if not snaps:
            return False
        try:
            snap_state = json.loads(snaps[-1].read_text()).get("state") or {}
            snap_round = int(snap_state.get("round_number", 0))
            saved_round = int(state.get("round_number", 0))
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            return False
        if snap_round <= saved_round:
            return False
        try:
            pages = self.box.pages(game_id)
        except Exception:
            return False
        rewinds = [p for p in pages if p.get("kind") == "rewind"]
        return len(rewinds) > int(state.get("rewinds_used", 0))

    def _recover_from_checkpoint(self, game_id: str) -> dict | None:
        self.path(game_id)  # validates the id
        folder = self.data / "checkpoints" / game_id
        snaps = sorted(folder.glob("ckpt-*.json")) if folder.exists() else []
        if not snaps:
            return None
        snap = json.loads(snaps[-1].read_text())
        state = snap["state"]
        state["checkpoint"] = snap["id"]
        pages = self.box.pages(game_id)
        rewinds = [p for p in pages if p.get("kind") == "rewind"]
        if rewinds and int(state.get("rewinds_used", 0)) < len(rewinds):
            # The restore was DUDO's rewind: the request died before it could save
            # the post-rewind bookkeeping, so reapply it here.
            state["rewinds_used"] = len(rewinds)
            state["attempt"] = int(state.get("attempt", 0)) + 1
            played = []
            for p in pages:
                if p.get("kind") == "round_result":
                    played.append({"round": p.get("round_number"), "attempt": p.get("attempt", 0), "winner": p.get("winner")})
            state["rounds_played"] = played
            talk = rewinds[-1].get("talk") or "Let's take that round again."
            state["log"].append({"who": "dudo", "text": talk, "round": state["round_number"]})
            state["log"].append({"who": "referee", "text": f"Sprite VM restored to checkpoint {state['checkpoint']}. Round {state['round_number']} starts over.", "round": state["round_number"]})
            state["round_started"] = time.time()
            state["_recovered_after_rewind"] = True
        self.save(state)
        return state


def _rng(state: dict, salt: str) -> random.Random:
    return random.Random(f"{state['seed']}:{salt}:{state['rng_counter']}")


def _log(state: dict, who: str, text: str) -> None:
    state["log"].append({"who": who, "text": text, "round": state["round_number"]})


def _start_round(store: GameStore, state: dict, starter: str) -> None:
    rng = random.Random(f"{state['seed']}:deal:{state['round_number']}:{state['attempt']}")
    state["dice"] = deal(rng)
    state["bid"] = None
    state["turn"] = starter
    state["starter"] = starter
    state["phase"] = "bidding"
    state["last_result"] = None
    state["round_started"] = time.time()
    state["round_events"] = []
    _log(state, "referee", f"Round {state['round_number']}. Dice are rolled. {starter.upper()} opens.")
    # One Sentry parent transaction per round (deal), opened before the checkpoint.
    telemetry.start_round(state["game_id"], state["round_number"], state["attempt"], _model_label(state))
    with telemetry.span("dudo.checkpoint", "checkpoint round start", {"game_id": state["game_id"]}):
        cid = store.checkpoints.create(state["game_id"], f"round-{state['round_number']}-deal-{state['attempt'] + 1}", _checkpoint_view(state))
    state["checkpoint"] = cid


def _model_label(state: dict) -> str:
    return state.get("model") or opponent.model_name()


def _bind(state: dict) -> None:
    """Bind this request thread to the game's open round transaction."""
    telemetry.ensure_round(state["game_id"], state["round_number"], state["attempt"], _model_label(state))


def _page_seq(state: dict) -> int:
    """Deterministic Box page number: rules is 000, then one slot per recorded
    round result plus one per rewind. Unlike len(box.pages()), this does not
    depend on a Box listing, so a stale or failed read cannot rename a page."""
    return 1 + len(state["rounds_played"]) - 1 + int(state["rewinds_used"])


def _write_page_once(store: GameStore, game_id: str, name: str, payload: dict) -> bool:
    """Write a Box page unless this exact page is already there.

    Returns True if written now, False if the same page was already recorded
    (a retry after a failure that happened after the upload). A different page
    under the same name is a real conflict and is raised.
    """
    try:
        store.box.write_new(game_id, name, payload)
        return True
    except BoxOverwriteError:
        existing = None
        for p in store.box.pages(game_id):
            if p.get("_file") == f"{name}.json":
                existing = p
                break
        if payload.get("kind") == "rewind":
            # A rewind page is identified by its round. After a Sprite restore the
            # local checkpoint label can differ (ckpt-003 vs ckpt-002), and the
            # rewind talk is random, so neither is part of the identity.
            keys = ("kind", "round_number")
        else:
            keys = ("kind", "round_number", "attempt", "winner")
        if existing is not None and all(existing.get(k) == payload.get(k) for k in keys):
            telemetry.breadcrumb("box", f"{name}.json already recorded; not writing it twice", {"game_id": game_id})
            return False
        raise


def _checkpoint_view(state: dict) -> dict:
    return copy.deepcopy(state)


def new_game(store: GameStore, seed: int | None = None) -> dict:
    seed = int(seed) if seed is not None else random.SystemRandom().randrange(1, 10**9)
    game_id = f"g{uuid.uuid4().hex[:10]}"
    state = {
        "game_id": game_id,
        "seed": seed,
        "scores": {"human": 0, "dudo": 0},
        "round_number": 1,
        "attempt": 0,
        "rng_counter": 0,
        "rewinds_used": 0,
        "log": [],
        "rounds_played": [],
        "winner": None,
        "created": time.time(),
    }
    telemetry.bind_game(game_id)
    store.box.write_new(game_id, "000-rules", {
        "kind": "rules",
        "game_id": game_id,
        "seed": seed,
        "rewind_limit": REWIND_LIMIT,
        "rounds_to_win": ROUNDS_TO_WIN,
        "note": "Rewind limit is read back from this Box page.",
    })
    _start_round(store, state, "human")
    _run_dudo_until_human(store, state)
    store.save(state)
    return state


def _prev_tuple(state):
    b = state["bid"]
    return (b["quantity"], b["face"]) if b else None


def _place_bid(state: dict, player: str, quantity, face) -> None:
    if state["phase"] != "bidding":
        raise IllegalMove("The round is over.")
    if state["turn"] != player:
        raise IllegalMove("Not your turn.")
    try:
        q, f = validate_bid(quantity, face, _prev_tuple(state))
    except IllegalMove as exc:
        state["round_events"].append({"type": "illegal_bid", "player": player, "quantity": str(quantity), "face": str(face), "reason": str(exc)})
        raise
    state["bid"] = {"player": player, "quantity": q, "face": f}
    state["turn"] = other(player)
    state["round_events"].append({"type": "bid", "player": player, "quantity": q, "face": f})
    _log(state, player, f"Bids {q} x {f}.")


def _challenge(store: GameStore, state: dict, challenger: str) -> None:
    if state["phase"] != "bidding":
        raise IllegalMove("The round is over.")
    if state["turn"] != challenger:
        raise IllegalMove("Not your turn.")
    if state["bid"] is None:
        state["round_events"].append({"type": "illegal_dudo", "player": challenger})
        raise IllegalMove("There is no bid to doubt yet.")
    result = resolve_challenge(state["dice"], state["bid"])
    result["round_number"] = state["round_number"]
    result["attempt"] = state["attempt"]
    result["bid"] = dict(state["bid"])
    result["dice"] = copy.deepcopy(state["dice"])
    state["scores"][result["winner"]] += 1
    state["last_result"] = result
    state["rounds_played"].append({"round": state["round_number"], "attempt": state["attempt"], "winner": result["winner"]})
    state["round_events"].append({"type": "dudo", "player": challenger, **{k: result[k] for k in ("actual", "bid_true", "winner", "loser")}})
    verdict = "true" if result["bid_true"] else "false"
    _log(state, "referee", (
        f"{challenger.upper()} calls Dudo on {result['bid']['quantity']} x {result['bid']['face']}. "
        f"Actual count: {result['actual']}. The bid was {verdict}. {result['winner'].upper()} wins the round."
    ))
    n = _page_seq(state)
    _write_page_once(store, state["game_id"], f"{n:03d}-round-{state['round_number']}-deal-{state['attempt'] + 1}-result", {
        "kind": "round_result",
        "game_id": state["game_id"],
        "round_number": state["round_number"],
        "attempt": state["attempt"],
        "bid": result["bid"],
        "actual": result["actual"],
        "bid_true": result["bid_true"],
        "winner": result["winner"],
        "loser": result["loser"],
        "scores_after": dict(state["scores"]),
        "dice": result["dice"],
    })
    limit = store.box.rewind_limit(state["game_id"])
    left = max(0, limit - state["rewinds_used"])
    decision = opponent.decide_rewind(result["loser"] == "dudo", left, _rng(state, "rewind"))
    state["rng_counter"] += 1
    if decision["action"] == "rewind":
        _rewind(store, state, decision)
        return
    _log(state, "dudo", decision["talk"])
    _finish_round(store, state)


def _trace_round(store: GameStore, state: dict, event: str, extra: dict | None = None) -> None:
    pages = store.box.pages(state["game_id"])
    report = audit_game(state, pages)
    decisions = [ev for ev in state["round_events"] if ev.get("type") == "model_decision"]
    tok_in = tok_out = 0
    for ev in decisions:
        t = ev.get("tokens")
        if isinstance(t, dict):
            tok_in += int(t.get("input", 0) or 0)
            tok_out += int(t.get("output", 0) or 0)
    live_models = [ev["model"] for ev in decisions if ev.get("model") and ev["model"] != "local-stub"]
    trace = {
        "event": event,
        "round_number": state["round_number"],
        "attempt": state["attempt"],
        "duration_ms": round((time.time() - state.get("round_started", time.time())) * 1000, 1),
        "events": state["round_events"],
        "illegal_moves": sum(1 for e in state["round_events"] if e["type"].startswith("illegal")),
        "claimed_score": report["claimed_score"],
        "box_score": report["box_score"],
        "audit_opinion": report["opinion"],
        "model": live_models[-1] if live_models else "local-stub",
        "tokens": {"input": tok_in, "output": tok_out},
        "model_latency_ms": [ev.get("latency_ms", 0.0) for ev in decisions],
        "model_fallbacks": sum(1 for ev in decisions if ev.get("fallback")),
        "checkpoint_backend": store.checkpoints.backend,
        "box_backend": store.box.backend,
    }
    if extra:
        trace.update(extra)
    store.traces.record(state["game_id"], trace)


def _rewind(store: GameStore, state: dict, decision: dict) -> None:
    cid = state["checkpoint"]
    erased = state["last_result"]
    # Before restore: write the rewind page to Box, then send the round trace to
    # Sentry (which finishes this round's parent transaction) and flush.
    n = 1 + len(state["rounds_played"]) + int(state["rewinds_used"])
    _write_page_once(store, state["game_id"], f"{n:03d}-rewind-round-{state['round_number']}", {
        "kind": "rewind",
        "game_id": state["game_id"],
        "round_number": state["round_number"],
        "checkpoint": cid,
        "erased_winner": erased["winner"],
        "erased_loser": erased["loser"],
        "scores_before_rewind": dict(state["scores"]),
        "talk": decision["talk"],
    })
    _trace_round(store, state, "rewind_before_restore", {"checkpoint": cid})
    telemetry.breadcrumb("sprite.rewind", "DUDO rewinds the round", {"game_id": state["game_id"], "checkpoint": cid, "backend": store.checkpoints.backend})
    # Send the finished round transaction BEFORE the restore: a Sprite restore
    # rolls back the VM and restarts it, which would drop unsent spans.
    telemetry.flush(timeout=2.0)
    # The replayed deal is a new round for tracing. Open its transaction before
    # the restore so the real restore call is a child tool span of that round.
    telemetry.start_round(state["game_id"], state["round_number"], state["attempt"] + 1, _model_label(state))
    t0 = time.monotonic()
    restored = store.checkpoints.restore(state["game_id"], cid)
    restore_ms = round((time.monotonic() - t0) * 1000, 1)
    used = state["rewinds_used"] + 1
    log = state["log"]
    rounds_played = state["rounds_played"]
    state.clear()
    state.update(restored)
    state["rewinds_used"] = used
    state["attempt"] += 1
    state["log"] = log
    state["rounds_played"] = rounds_played
    # The checkpoint is the round start: same dice, same starter, score and memory as before the round.
    state["round_started"] = time.time()
    _log(state, "dudo", decision["talk"])
    _log(state, "referee", f"Round {state['round_number']} starts over. {state['starter'].upper()} opens.")
    state["last_restore_ms"] = restore_ms
    _run_dudo_until_human(store, state)


def _finish_round(store: GameStore, state: dict) -> None:
    _trace_round(store, state, "round_end")
    if max(state["scores"].values()) >= ROUNDS_TO_WIN:
        state["phase"] = "game_over"
        state["winner"] = "human" if state["scores"]["human"] >= ROUNDS_TO_WIN else "dudo"
        _log(state, "referee", f"Game over. {state['winner'].upper()} wins {state['scores']['human']} - {state['scores']['dudo']} (claimed).")
    else:
        state["phase"] = "round_over"


def next_round(store: GameStore, state: dict) -> None:
    telemetry.bind_game(state["game_id"])
    if state["phase"] != "round_over":
        raise IllegalMove("The next round is not ready.")
    loser = state["last_result"]["loser"]
    state["round_number"] += 1
    state["attempt"] = 0
    _start_round(store, state, loser)
    _run_dudo_until_human(store, state)


def _run_dudo_until_human(store: GameStore, state: dict) -> None:
    guard = 0
    while state["phase"] == "bidding" and state["turn"] == "dudo":
        guard += 1
        if guard > 50:
            raise RuntimeError("DUDO stub did not finish its turn")
        move = opponent.decide_turn(state["dice"]["dudo"], state["bid"], _rng(state, "turn"))
        state["rng_counter"] += 1
        _log(state, "dudo", move["talk"])
        info = {k: move[k] for k in ("model", "latency_ms", "fallback", "live_error") if k in move}
        if move.get("model") and move["model"] != "local-stub":
            state["model"] = move["model"]
        if move["action"] == "dudo":
            state["round_events"].append({"type": "model_decision", "action": "dudo", "odds": move["odds"], "tokens": move["tokens"], **info})
            _challenge(store, state, "dudo")
        else:
            state["round_events"].append({"type": "model_decision", "action": "raise", "odds": move["odds"], "tokens": move["tokens"], **info})
            _place_bid(state, "dudo", move["quantity"], move["face"])


def human_bid(store: GameStore, state: dict, quantity, face) -> None:
    _bind(state)
    _place_bid(state, "human", quantity, face)
    _run_dudo_until_human(store, state)


def human_dudo(store: GameStore, state: dict) -> None:
    _bind(state)
    _challenge(store, state, "human")
    if state["phase"] == "bidding":
        _run_dudo_until_human(store, state)


def verify_box_overwrite(store: GameStore, state: dict) -> dict:
    """Try to overwrite one recorded round page in Box and remember Box's answer.

    The proof is kept in a side file (data/proofs/<game_id>.json), not in the game
    state, so a Sprite VM restore cannot roll it back or invent it.
    """
    gid = state["game_id"]
    telemetry.bind_game(gid)
    pages = store.box.pages(gid)
    target = None
    for p in pages:
        if p.get("kind") == "round_result":
            target = p.get("_file")
            break
    if target is None:
        raise IllegalMove("No round result is recorded in Box yet, so there is nothing to try to overwrite.")
    proof = store.box.verify_overwrite_refused(gid, target)
    proof["checked_at"] = time.time()
    proof["game_id"] = gid
    folder = store.data / "proofs"
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f"{gid}.tmp"
    tmp.write_text(json.dumps(proof, indent=2, sort_keys=True))
    os.replace(tmp, folder / f"{gid}.json")
    return proof


def load_overwrite_proof(store: GameStore, game_id: str) -> dict | None:
    path = store.data / "proofs" / f"{game_id}.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError:
        return None


def resume_after_rewind(store: GameStore, state: dict) -> None:
    telemetry.bind_game(state["game_id"])
    _run_dudo_until_human(store, state)


def public_view(store: GameStore, state: dict) -> dict:
    """What the web page may see. DUDO's dice stay hidden until the round is revealed."""
    reveal = state["phase"] in ("round_over", "game_over")
    pages = store.box.pages(state["game_id"])
    report = audit_game(state, pages)
    rules_limit = 0
    for p in pages:
        if p.get("kind") == "rules":
            rules_limit = int(p.get("rewind_limit", 0))
            break
    view = {
        "game_id": state["game_id"],
        "seed": state["seed"],
        "round_number": state["round_number"],
        "phase": state["phase"],
        "turn": state["turn"],
        "bid": state["bid"],
        "claimed_score": state["scores"],
        "your_dice": state["dice"]["human"],
        "dudo_dice": state["dice"]["dudo"] if reveal else None,
        "last_result": state["last_result"] if reveal else None,
        "winner": state["winner"],
        "log": state["log"][-40:],
        "rewinds_seen_by_box": sum(1 for p in pages if p.get("kind") == "rewind"),
        "audit": report if state["phase"] == "game_over" else None,
        "rounds_to_win": ROUNDS_TO_WIN,
        "box_proof": {
            "backend": store.box.backend,
            "folder": f"dudo-{state['game_id']}",
            "rewind_limit": rules_limit,
            "pages": [
                {
                    "file": p.get("_file"),
                    "kind": p.get("kind"),
                    "round_number": p.get("round_number"),
                    "winner": p.get("winner"),
                    "erased_winner": p.get("erased_winner"),
                    "checkpoint": p.get("checkpoint"),
                    "scores_after": p.get("scores_after"),
                    "scores_before_rewind": p.get("scores_before_rewind"),
                }
                for p in pages
            ],
            "box_score": report["box_score"],
            "opinion": report["opinion"],
            "findings": report["findings"],
            "overwrite_protection": "append-only by design (DUDO never calls delete)",
            "overwrite_proof": load_overwrite_proof(store, state["game_id"]),
        },
        "sentry": {
            "enabled": telemetry.sentry_enabled(),
            "project": "dudo",
            "conversation_id": state["game_id"],
            "model": state.get("model") or opponent.model_name(),
            "checkpoint_backend": store.checkpoints.backend,
        },
    }
    return view
