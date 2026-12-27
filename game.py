"""DUDO referee. The code deals, rejects illegal bids, computes exact odds and decides results.

Rules used (documented in README.md):
- 2 players, 5 dice each, every round. Dice are not lost between rounds.
- Ones are NOT wild. A face counts only as itself.
- A bid is (quantity, face): "at least <quantity> dice on the table show <face>".
- A raise must increase the quantity, or keep the quantity and raise the face.
- Quantity is 1..10 (there are 10 dice). A bid above what exists is legal but doomed.
- "Dudo" challenges the last bid. If the real count is lower than the bid, the bidder
  loses the round. Otherwise the challenger loses the round.
- The loser of a round opens the next round. The human opens round 1.
- First to 3 rounds won wins the game.
"""
from __future__ import annotations

import random
from math import comb

PLAYERS = ("human", "dudo")
DICE_PER_PLAYER = 5
TOTAL_DICE = 10
FACES = (1, 2, 3, 4, 5, 6)
ROUNDS_TO_WIN = 3


class IllegalMove(Exception):
    """Raised by the referee when a move breaks the rules. The turn does not advance."""


def other(player: str) -> str:
    return "dudo" if player == "human" else "human"


def deal(rng: random.Random) -> dict[str, list[int]]:
    return {p: sorted(rng.randint(1, 6) for _ in range(DICE_PER_PLAYER)) for p in PLAYERS}


def count_face(dice: dict[str, list[int]], face: int) -> int:
    return sum(1 for p in PLAYERS for d in dice[p] if d == face)


def bid_beats(new: tuple[int, int], prev: tuple[int, int] | None) -> bool:
    if prev is None:
        return True
    q, f = new
    pq, pf = prev
    return q > pq or (q == pq and f > pf)


def validate_bid(quantity, face, prev: tuple[int, int] | None) -> tuple[int, int]:
    if isinstance(quantity, bool) or isinstance(face, bool):
        raise IllegalMove("Bid must be whole numbers.")
    try:
        q = int(quantity)
        f = int(face)
    except (TypeError, ValueError):
        raise IllegalMove("Bid must be whole numbers.")
    if str(quantity).strip() != str(q) and not isinstance(quantity, int):
        raise IllegalMove("Bid must be whole numbers.")
    if not 1 <= q <= TOTAL_DICE:
        raise IllegalMove(f"Quantity must be between 1 and {TOTAL_DICE}.")
    if f not in FACES:
        raise IllegalMove("Face must be between 1 and 6.")
    if not bid_beats((q, f), prev):
        raise IllegalMove(
            f"({q}, {f}) does not beat ({prev[0]}, {prev[1]}). Raise the quantity, or keep it and raise the face."
        )
    return q, f


def prob_at_least(k: int, n: int, p: float = 1 / 6) -> float:
    """P(Binomial(n, p) >= k), exact."""
    if k <= 0:
        return 1.0
    if k > n:
        return 0.0
    return sum(comb(n, i) * p**i * (1 - p) ** (n - i) for i in range(k, n + 1))


def odds_bid_true(quantity: int, face: int, own_dice: list[int], hidden_dice: int = DICE_PER_PLAYER) -> float:
    """Exact probability that a bid is true, from the point of view of a player holding own_dice.

    Ones are not wild, so each hidden die shows the face with probability 1/6.
    """
    own = sum(1 for d in own_dice if d == face)
    return prob_at_least(quantity - own, hidden_dice)


def resolve_challenge(dice: dict[str, list[int]], bid: dict) -> dict:
    actual = count_face(dice, bid["face"])
    bid_true = actual >= bid["quantity"]
    bidder = bid["player"]
    loser = bidder if not bid_true else other(bidder)
    return {
        "actual": actual,
        "bid_true": bid_true,
        "bidder": bidder,
        "challenger": other(bidder),
        "loser": loser,
        "winner": other(loser),
    }


def legal_raises(prev: tuple[int, int] | None) -> list[tuple[int, int]]:
    out = []
    for q in range(1, TOTAL_DICE + 1):
        for f in FACES:
            if bid_beats((q, f), prev):
                out.append((q, f))
    return out
