"""Optional Sentry wiring for DUDO, including per-round Agent Tracing.

Sentry is used only when SENTRY_DSN is set. Without it every function here is a
no-op, so the offline stub mode and the local tests never import sentry_sdk.
If SENTRY_DSN is set but sentry_sdk is not installed, DUDO logs a clear error
(and raises when DUDO_STRICT_LIVE=1) instead of pretending traces were sent.

Agent Tracing model:
- Each round (each deal, including a replayed deal after a rewind) opens ONE
  parent transaction, op "dudo.round", when the round starts.
- A round spans several HTTP requests, and ThreadingHTTPServer handles each
  request on its own thread, so the parent transaction is kept in a process-wide
  map keyed by game id. Child spans are created with parent.start_child(), so
  the real Gemini calls (gen_ai.chat) and the real Box / Sprite tool calls
  (gen_ai.execute_tool) are nested under that round transaction with their real
  durations, whichever request thread runs them.
- The round transaction is finished at round end, or just before a Sprite VM
  restore (which restarts the VM), after sentry_sdk.flush(timeout=2.0).
"""
from __future__ import annotations

import contextlib
import logging
import os
import threading
import time

log = logging.getLogger("dudo")

_sdk = None
_enabled = False
_initialized = False

_rounds_lock = threading.Lock()
_rounds: dict[str, dict] = {}      # game_id -> {"txn": Transaction, "key": (round, attempt), "started": float}
_local = threading.local()        # current game id on this request thread


def strict_live() -> bool:
    return os.environ.get("DUDO_STRICT_LIVE", "") == "1"


def init_sentry() -> bool:
    """Initialise Sentry once if SENTRY_DSN is set. Returns True when active."""
    global _sdk, _enabled, _initialized
    if _initialized:
        return _enabled
    _initialized = True
    dsn = os.environ.get("SENTRY_DSN", "").strip()
    if not dsn:
        return False
    try:
        import sentry_sdk  # type: ignore
    except ImportError as exc:
        msg = "SENTRY_DSN is set but sentry_sdk is not installed (pip install -r requirements.txt)"
        log.error(msg)
        if strict_live():
            raise RuntimeError(msg) from exc
        return False
    sentry_sdk.init(dsn=dsn, traces_sample_rate=1.0, send_default_pii=False)
    _sdk = sentry_sdk
    _enabled = True
    log.info("Sentry enabled (traces_sample_rate=1.0, send_default_pii=False)")
    return True


def sentry_enabled() -> bool:
    return init_sentry()


def flush(timeout: float = 2.0) -> None:
    """Send finished transactions now (used before a Sprite VM restore)."""
    if not init_sentry():
        return
    try:
        _sdk.flush(timeout=timeout)
    except Exception as exc:  # pragma: no cover - never break a game
        log.error("Sentry flush failed: %s", exc)


# ---------------------------------------------------------------------------
# Round transactions
# ---------------------------------------------------------------------------

def bind_game(game_id: str | None) -> None:
    """Remember which game the current request thread is working on."""
    _local.game_id = game_id


def _current_round() -> dict | None:
    gid = getattr(_local, "game_id", None)
    if not gid:
        return None
    with _rounds_lock:
        return _rounds.get(gid)


def start_round(game_id: str, round_number: int, attempt: int, model: str) -> None:
    """Open the parent transaction for one round, unless it is already open."""
    bind_game(game_id)
    if not init_sentry():
        return
    key = (round_number, attempt)
    with _rounds_lock:
        cur = _rounds.get(game_id)
        if cur is not None and cur["key"] == key:
            return
        if cur is not None:
            # Previous round never finished (e.g. an error mid-round): close it.
            try:
                cur["txn"].finish()
            except Exception:  # pragma: no cover
                pass
        txn = _sdk.start_transaction(op="dudo.round", name=f"dudo round {round_number} deal {attempt + 1}")
        try:
            txn.set_tag("dudo.game_id", game_id)
            txn.set_tag("gen_ai.conversation.id", game_id)
            txn.set_tag("gen_ai.request.model", model)
            txn.set_tag("dudo.round_number", str(round_number))
            txn.set_tag("dudo.attempt", str(attempt))
        except Exception:  # pragma: no cover
            pass
        _rounds[game_id] = {"txn": txn, "key": key, "started": time.time(), "model_ms": 0.0, "calls": 0}


def ensure_round(game_id: str, round_number: int, attempt: int, model: str) -> None:
    """Bind this thread to the game and make sure its round transaction is open.

    After a Sprite VM restore the server process may have restarted, so the
    in-memory transaction is gone; the next request reopens one for the round.
    """
    start_round(game_id, round_number, attempt, model)


def finish_round(game_id: str, trace: dict | None = None, status: str = "ok") -> None:
    """Attach the round summary (audit opinion, tokens, ...) and finish the parent."""
    if not init_sentry():
        return
    with _rounds_lock:
        cur = _rounds.pop(game_id, None)
    if cur is None:
        return
    txn = cur["txn"]
    trace = trace or {}
    try:
        if trace.get("audit_opinion") is not None:
            txn.set_tag("dudo.audit_opinion", str(trace.get("audit_opinion")))
        if trace.get("model"):
            txn.set_tag("gen_ai.request.model", str(trace.get("model")))
        txn.set_tag("dudo.event", str(trace.get("event", status)))
        for k, v in trace.items():
            if k == "events":
                continue
            _set(txn, f"dudo.{k}", v)
        tokens = trace.get("tokens") or {}
        if isinstance(tokens, dict):
            tin = int(tokens.get("input", 0) or 0)
            tout = int(tokens.get("output", 0) or 0)
            _set(txn, "gen_ai.usage.input_tokens", tin)
            _set(txn, "gen_ai.usage.output_tokens", tout)
            _set(txn, "gen_ai.usage.total_tokens", tin + tout)
        _set(txn, "dudo.gemini_calls", cur["calls"])
        _set(txn, "dudo.gemini_latency_ms_total", round(cur["model_ms"], 1))
        txn.set_status("ok" if status == "ok" else status)
    except Exception:  # pragma: no cover
        pass
    try:
        txn.finish()
    except Exception as exc:  # pragma: no cover
        log.error("Sentry round finish failed: %s", exc)


def open_round_ids() -> list[str]:
    with _rounds_lock:
        return list(_rounds)


# ---------------------------------------------------------------------------
# Child spans
# ---------------------------------------------------------------------------

def _set(s, key: str, value) -> None:
    try:
        if isinstance(value, (dict, list)):
            import json
            value = json.dumps(value, sort_keys=True)
        s.set_data(key, value)
    except Exception:  # pragma: no cover - defensive
        pass


def set_span_data(s, data: dict) -> None:
    if s is None:
        return
    for k, v in data.items():
        _set(s, k, v)


@contextlib.contextmanager
def span(op: str, name: str, data: dict | None = None):
    """Child span under the current game's round transaction.

    Outside any round (or with Sentry off) nothing is recorded, so no orphan
    spans or stray transactions are sent.
    """
    if not init_sentry():
        yield None
        return
    cur = _current_round()
    if cur is None:
        yield None
        return
    child = cur["txn"].start_child(op=op, name=name)
    for k, v in (data or {}).items():
        _set(child, k, v)
    try:
        yield child
    except Exception:
        try:
            child.set_status("internal_error")
        except Exception:  # pragma: no cover
            pass
        raise
    finally:
        child.finish()


def record_model_call(latency_ms: float) -> None:
    cur = _current_round()
    if cur is not None:
        cur["calls"] += 1
        cur["model_ms"] += float(latency_ms or 0.0)


def breadcrumb(category: str, message: str, data: dict | None = None, level: str = "info") -> None:
    if not init_sentry():
        return
    _sdk.add_breadcrumb(category=category, message=message, data=data or {}, level=level)


def capture_exception(exc: BaseException) -> None:
    if not init_sentry():
        return
    _sdk.capture_exception(exc)


def capture_trace(trace: dict) -> None:
    """Finish the round's parent transaction with this round summary.

    The old implementation opened a NEW transaction here, after the round was
    over, and recreated gen_ai.chat spans from recorded events, so those spans
    lasted ~0.03 ms and the real spans were orphans. Now the real spans were
    already recorded live under the round transaction, which is finished here.
    """
    if not init_sentry():
        return
    game_id = trace.get("conversation_id", "")
    finish_round(game_id, trace)
    breadcrumb("dudo.trace", str(trace.get("event")), {"game_id": game_id})
