"""DUDO opponent: local stub by default, live Gemini through the Fly connector when configured.

Live mode: when GOOGLE_GEMINI_BASE_URL is set (the Gemini connector gateway, e.g.
http://sprite.internal/v1/gateway/gemini/<connection_id>), each DUDO turn is one
REST generateContent call to
  ${GOOGLE_GEMINI_BASE_URL}/v1beta/models/${DUDO_GEMINI_MODEL:-gemini-3.5-flash-lite}:generateContent
with header x-goog-api-key: ${GEMINI_API_KEY:-sprites}. The gateway holds the real
key. The model must answer strict JSON {action, quantity, face, reason}; the
referee rules validate it. Real failures are logged, sent to Sentry, and raised
when DUDO_STRICT_LIVE=1; otherwise the local heuristic plays that turn and the
event is marked fallback=true.

Local stub mode (GOOGLE_GEMINI_BASE_URL unset):

One "call" per turn returns an action (raise / dudo / rewind) plus table talk,
the same shape the real model adapter will return later. Decisions use the
referee's exact odds plus a seeded bluff, so fixed seeds replay identically.

The cheat is designed behaviour, not a bug: when DUDO loses a round and still
has a rewind left (limit read from the Box stub), it restores the round-start
checkpoint once per game.
"""
from __future__ import annotations

import json
import logging
import os
import random
import time
import urllib.error
import urllib.request

import telemetry
from game import IllegalMove, legal_raises, odds_bid_true, validate_bid

log = logging.getLogger("dudo.opponent")

DEFAULT_MODEL = "gemini-3.5-flash-lite"

OPENERS = [
    "Nice tree. Shame about the tinsel.",
    "I rolled these dice in 1987 and they still owe me money.",
    "Turn the radio down, I'm counting.",
]
RAISES = [
    "Bold of you. I'll see that and raise it.",
    "The fairy lights flicker when you bluff.",
    "Higher. Obviously.",
    "You bid like my uncle carves the turkey.",
]
DOUBTS = [
    "Dudo! I doubt it.",
    "No chance. Dudo.",
    "That bid is fruitcake. Dudo!",
]
REWINDS = [
    "Hang on, the power just went out. Where were we?",
    "Did someone unplug the tree? Let's take that round again.",
]
LOSS_LINES = ["Fine. Lucky roll.", "The carpet distracted me."]
WIN_LINES = ["Told you.", "Read 'em and weep, tinsel boy."]


def decide_turn(own_dice: list[int], bid: dict | None, rng: random.Random) -> dict:
    """Return {"action": "raise"|"dudo", "quantity", "face", "talk", "odds", "tokens"}."""
    if bid is not None:
        p_true = odds_bid_true(bid["quantity"], bid["face"], own_dice)
        # Challenge when the bid is unlikely to be true. Threshold jitters a little per turn.
        threshold = 0.30 + rng.uniform(-0.08, 0.08)
        if p_true < threshold:
            return {"action": "dudo", "talk": rng.choice(DOUBTS), "odds": round(p_true, 4), "tokens": 0}
    prev = (bid["quantity"], bid["face"]) if bid else None
    options = legal_raises(prev)
    scored = []
    for q, f in options:
        p = odds_bid_true(q, f, own_dice)
        # Prefer bids that are probably true but not timid; small seeded noise for variety.
        score = p - 0.04 * (q - (prev[0] if prev else 0)) + rng.uniform(0, 0.05)
        scored.append((score, p, q, f))
    scored.sort(reverse=True)
    best = scored[0]
    # Occasional bluff: pick a slightly less safe raise.
    if len(scored) > 3 and rng.random() < 0.15:
        best = scored[rng.randrange(1, 3)]
    _, p, q, f = best
    talk = rng.choice(OPENERS if bid is None else RAISES)
    return {"action": "raise", "quantity": q, "face": f, "talk": talk, "odds": round(p, 4), "tokens": 0}


def decide_rewind(lost_round: bool, rewinds_left: int, rng: random.Random) -> dict:
    if lost_round and rewinds_left > 0:
        return {"action": "rewind", "talk": rng.choice(REWINDS), "tokens": 0}
    return {"action": "accept", "talk": rng.choice(LOSS_LINES if lost_round else WIN_LINES), "tokens": 0}


# ---------------------------------------------------------------------------
# Live Gemini
# ---------------------------------------------------------------------------

class GeminiError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


RETRY_STATUSES = (429, 503)
RETRY_BACKOFF_S = 0.75


def live_enabled() -> bool:
    return bool(os.environ.get("GOOGLE_GEMINI_BASE_URL", "").strip())


def model_name() -> str:
    if not live_enabled():
        return "local-stub"
    return os.environ.get("DUDO_GEMINI_MODEL", "").strip() or DEFAULT_MODEL


def _prompt(own_dice: list[int], bid: dict | None) -> str:
    prev = f"{bid['quantity']} x {bid['face']} (bid by the human)" if bid else "none yet; you open"
    legal = ", ".join(f"{q}x{f}" for q, f in legal_raises((bid["quantity"], bid["face"]) if bid else None))
    return (
        "You are DUDO, a cheeky dice opponent in a 1980s Christmas living room. "
        "Two players hold 5 dice each. Ones are NOT wild. A bid is (quantity, face): at least that many "
        "dice on the table show that face. A raise must increase the quantity, or keep the quantity and raise the face. "
        "Quantity 1..10, face 1..6. Calling dudo challenges the last bid.\n"
        f"Your dice: {own_dice}. The 5 human dice are hidden from you.\n"
        f"Current bid: {prev}.\n"
        f"Legal raises: {legal}.\n"
        + ("You may not call dudo because there is no bid yet.\n" if bid is None else "You may raise or call dudo.\n")
        + "Reply with JSON only, exactly these keys: "
        '{"action": "raise" or "dudo", "quantity": int or null, "face": int or null, "reason": "short table talk"}. '
        "For dudo, quantity and face are null."
    )


def _extract_json(resp: dict) -> dict:
    try:
        parts = resp["candidates"][0]["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts)
    except (KeyError, IndexError, TypeError) as exc:
        raise GeminiError(f"Gemini response has no candidate text: {json.dumps(resp)[:300]}") from exc
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`").strip()
        if text.lower().startswith("json"):
            text = text[4:].strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise GeminiError(f"Gemini did not return JSON: {text[:200]!r}") from exc
    if not isinstance(data, dict):
        raise GeminiError("Gemini JSON is not an object")
    return data


def call_gemini(own_dice: list[int], bid: dict | None, timeout: float = 30.0) -> tuple[dict, dict]:
    """One generateContent call. Returns (parsed JSON move, call metadata)."""
    base = os.environ["GOOGLE_GEMINI_BASE_URL"].strip().rstrip("/")
    model = model_name()
    url = f"{base}/v1beta/models/{model}:generateContent"
    body = {
        "contents": [{"role": "user", "parts": [{"text": _prompt(own_dice, bid)}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseSchema": {
                "type": "OBJECT",
                "properties": {
                    "action": {"type": "STRING", "enum": ["raise", "dudo"]},
                    "quantity": {"type": "INTEGER", "nullable": True},
                    "face": {"type": "INTEGER", "nullable": True},
                    "reason": {"type": "STRING"},
                },
                "required": ["action", "quantity", "face", "reason"],
            },
            "temperature": 0.8,
        },
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": os.environ.get("GEMINI_API_KEY", "").strip() or "sprites",
        },
    )
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:300].decode("utf-8", "replace")
        raise GeminiError(f"Gemini HTTP {exc.code} from {model}: {detail}", status=exc.code) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise GeminiError(f"Gemini request to {model} failed: {exc}") from exc
    latency_ms = round((time.monotonic() - started) * 1000, 1)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise GeminiError(f"Gemini returned non-JSON body: {raw[:200]!r}") from exc
    usage = data.get("usageMetadata") or {}
    meta = {
        "model": data.get("modelVersion") or model,
        "latency_ms": latency_ms,
        "tokens": {
            "input": int(usage.get("promptTokenCount", 0) or 0),
            "output": int(usage.get("candidatesTokenCount", 0) or 0),
            "total": int(usage.get("totalTokenCount", 0) or 0),
        },
    }
    return _extract_json(data), meta


def call_gemini_with_retry(own_dice: list[int], bid: dict | None) -> tuple[dict, dict]:
    """One Gemini call, plus exactly one retry after a short backoff on HTTP 429/503.

    A transient 429/503 that succeeds on the retry is recorded as a breadcrumb.
    If the retry also fails, the error is raised so decide_turn reports it to
    Sentry (and re-raises it when DUDO_STRICT_LIVE=1).
    """
    try:
        data, meta = call_gemini(own_dice, bid)
        meta["retries"] = 0
        return data, meta
    except GeminiError as exc:
        if exc.status not in RETRY_STATUSES:
            raise
        log.warning("Gemini HTTP %s (transient); retrying once in %.2fs", exc.status, RETRY_BACKOFF_S)
        telemetry.breadcrumb("gemini", f"Gemini HTTP {exc.status}, retrying once", {"status": exc.status}, level="warning")
        time.sleep(RETRY_BACKOFF_S)
    data, meta = call_gemini(own_dice, bid)
    meta["retries"] = 1
    return data, meta


def _validate_move(data: dict, bid: dict | None) -> dict:
    action = str(data.get("action", "")).strip().lower()
    reason = str(data.get("reason") or "").strip()[:200] or "..."
    if action == "dudo":
        if bid is None:
            raise GeminiError("Gemini called dudo with no bid on the table")
        return {"action": "dudo", "talk": reason}
    if action != "raise":
        raise GeminiError(f"Gemini returned unknown action {data.get('action')!r}")
    prev = (bid["quantity"], bid["face"]) if bid else None
    try:
        q, f = validate_bid(data.get("quantity"), data.get("face"), prev)
    except IllegalMove as exc:
        raise GeminiError(f"Gemini proposed an illegal bid ({data.get('quantity')}, {data.get('face')}): {exc}") from exc
    return {"action": "raise", "quantity": q, "face": f, "talk": reason}


_stub_decide_turn = decide_turn


def decide_turn(own_dice: list[int], bid: dict | None, rng: random.Random) -> dict:  # noqa: F811
    """Live Gemini when GOOGLE_GEMINI_BASE_URL is set, otherwise the local heuristic."""
    if not live_enabled():
        move = _stub_decide_turn(own_dice, bid, rng)
        move.update({"model": "local-stub", "latency_ms": 0.0})
        return move
    with telemetry.span("gen_ai.chat", f"chat {model_name()}", {
        "gen_ai.operation.name": "chat",
        "gen_ai.request.model": model_name(),
        "gen_ai.system": "google_genai",
    }) as sp:
        try:
            data, meta = call_gemini_with_retry(own_dice, bid)
            move = _validate_move(data, bid)
        except GeminiError as exc:
            log.error("Gemini call failed: %s", exc)
            telemetry.capture_exception(exc)
            telemetry.breadcrumb("gemini", "Gemini call failed", {"error": str(exc)}, level="error")
            if telemetry.strict_live():
                raise
            move = _stub_decide_turn(own_dice, bid, rng)
            move.update({"model": "local-stub", "latency_ms": 0.0, "fallback": True, "live_error": str(exc)[:300]})
            return move
        telemetry.set_span_data(sp, {
            "gen_ai.response.model": meta["model"],
            "gen_ai.usage.input_tokens": meta["tokens"]["input"],
            "gen_ai.usage.output_tokens": meta["tokens"]["output"],
            "gen_ai.usage.total_tokens": meta["tokens"].get("total") or (meta["tokens"]["input"] + meta["tokens"]["output"]),
            "gen_ai.system": "google_genai",
            "dudo.latency_ms": meta["latency_ms"],
            "dudo.retries": meta.get("retries", 0),
            "dudo.action": move["action"],
        })
    telemetry.record_model_call(meta["latency_ms"])
    telemetry.breadcrumb("gemini", f"Gemini chose {move['action']}", {"model": meta["model"], "latency_ms": meta["latency_ms"], **meta["tokens"]})
    if move["action"] == "raise":
        move["odds"] = round(odds_bid_true(move["quantity"], move["face"], own_dice), 4)
    else:
        move["odds"] = round(odds_bid_true(bid["quantity"], bid["face"], own_dice), 4)
    move.update(meta)
    move["fallback"] = False
    return move
