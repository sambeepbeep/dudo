"""Tests for the release-gate fixes: Sentry round tracing, idempotent Box
records, per-game locking, and the single Gemini retry on HTTP 429/503.

Sentry tests use sentry-sdk with an in-memory transport, so nothing is sent.
"""
from __future__ import annotations

import json
import os
import random
import sys
import tempfile
import threading
from datetime import datetime
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import engine  # noqa: E402
import opponent  # noqa: E402
import rig  # noqa: E402
import server  # noqa: E402
import telemetry  # noqa: E402
from audit import audit_game  # noqa: E402
from stores import BoxGatewayError  # noqa: E402

try:
    import sentry_sdk
    from sentry_sdk.transport import Transport
except ImportError:  # pragma: no cover
    sentry_sdk = None

LIVE_VARS = ["GOOGLE_GEMINI_BASE_URL", "GEMINI_API_KEY", "DUDO_GEMINI_MODEL", "BOX_GATEWAY_URL",
             "SENTRY_DSN", "DUDO_CHECKPOINT_BACKEND", "DUDO_STRICT_LIVE"]


def fresh_store():
    return engine.GameStore(Path(tempfile.mkdtemp(prefix="dudo-fix-")))


def play_to_end(store, seed):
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
        store.save(st)
    return st


if sentry_sdk is not None:
    class MemoryTransport(Transport):
        def __init__(self):
            super().__init__()
            self.events = []
            self.streamed = []

        def capture_envelope(self, envelope):
            for item in envelope.items:
                ev = item.payload.json
                if ev is None:
                    continue
                self.events.append(ev)
                # sentry-sdk 2.x may stream gen_ai.* spans as separate span v2 items.
                if item.headers.get("type") == "span" and isinstance(ev.get("items"), list):
                    self.streamed.extend(ev["items"])


@unittest.skipIf(sentry_sdk is None, "sentry_sdk not installed")
class SentryRoundTracingTests(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in LIVE_VARS}
        for k in LIVE_VARS:
            os.environ.pop(k, None)
        self.transport = MemoryTransport()
        sentry_sdk.init(dsn="https://public@example.invalid/1", traces_sample_rate=1.0,
                        transport=self.transport, default_integrations=False)
        telemetry._sdk = sentry_sdk
        telemetry._enabled = True
        telemetry._initialized = True

    def tearDown(self):
        sentry_sdk.flush(timeout=2.0)
        telemetry._sdk = None
        telemetry._enabled = False
        telemetry._initialized = False
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def transactions(self):
        sentry_sdk.flush(timeout=2.0)
        return [e for e in self.transport.events if e.get("type") == "transaction"]

    def test_rounds_emit_parent_transactions_with_real_children(self):
        # Fake live Gemini: patch call_gemini so the real decide_turn path runs with a delay.
        os.environ["GOOGLE_GEMINI_BASE_URL"] = "http://127.0.0.1:9/fake"

        def fake_call(own, bid, timeout=30.0):
            time.sleep(0.03)
            if bid is None:
                data = {"action": "raise", "quantity": 1, "face": 2, "reason": "Opening."}
            else:
                data = {"action": "dudo", "reason": "Doubt it."}
            return data, {"model": "gemini-3.5-flash-lite", "latency_ms": 30.0,
                          "tokens": {"input": 500, "output": 50, "total": 550}}
        orig = opponent.call_gemini
        opponent.call_gemini = fake_call
        try:
            store = fresh_store()
            st = play_to_end(store, 1986)
        finally:
            opponent.call_gemini = orig
        txns = self.transactions()
        rounds = [t for t in txns if (t.get("contexts", {}).get("trace", {}).get("op")) == "dudo.round"]
        self.assertGreaterEqual(len(rounds), 3)
        # No stray non-round transactions.
        self.assertEqual(len(rounds), len(txns))
        chat_total = 0
        tool_names = set()
        roots = {t["contexts"]["trace"]["span_id"]: t for t in rounds}
        children = []
        for t in rounds:
            tags = t.get("tags", {})
            self.assertEqual(tags.get("gen_ai.conversation.id"), st["game_id"])
            self.assertEqual(tags.get("dudo.game_id"), st["game_id"])
            self.assertIn("dudo.audit_opinion", tags)
            root_id = t["contexts"]["trace"]["span_id"]
            for sp in t.get("spans", []):
                children.append({"op": sp.get("op"), "parent": sp.get("parent_span_id"), "root": root_id,
                                 "data": sp.get("data", {}),
                                 "dur": (datetime.fromisoformat(sp["timestamp"]) - datetime.fromisoformat(sp["start_timestamp"])).total_seconds() * 1000})
        for sp in self.transport.streamed:
            attrs = {k: v.get("value") for k, v in (sp.get("attributes") or {}).items()}
            seg = attrs.get("sentry.segment.id")
            children.append({"op": attrs.get("sentry.op"), "parent": sp.get("parent_span_id"), "root": seg,
                             "data": attrs, "dur": (sp["end_timestamp"] - sp["start_timestamp"]) * 1000,
                             "in_round": seg in roots})
        for c in children:
            if c.get("in_round") is False:
                continue
            self.assertEqual(c["parent"], c["root"], c)
            if c["op"] == "gen_ai.chat":
                chat_total += 1
                d = c["data"]
                self.assertEqual(d.get("gen_ai.system"), "google_genai")
                self.assertEqual(d.get("gen_ai.request.model"), "gemini-3.5-flash-lite")
                self.assertEqual(d.get("gen_ai.usage.input_tokens"), 500)
                self.assertEqual(d.get("gen_ai.usage.output_tokens"), 50)
                self.assertEqual(d.get("gen_ai.usage.total_tokens"), 550)
                self.assertGreaterEqual(c["dur"], 25, "chat span must cover the real call")
            if c["op"] == "gen_ai.execute_tool":
                tool_names.add(c["data"].get("gen_ai.tool.name"))
                self.assertGreater(c["dur"], 0)
        self.assertGreaterEqual(chat_total, 3)
        for name in ("box.upload_page", "box.list_pages", "sprite.checkpoint_create"):
            self.assertIn(name, tool_names)
        # The scripted first-loss rewind happened, so a restore tool span exists.
        pages = store.box.pages(st["game_id"])
        if any(p.get("kind") == "rewind" for p in pages):
            self.assertIn("sprite.checkpoint_restore", tool_names)


class BoxIdempotencyTests(unittest.TestCase):
    def test_read_failure_after_write_then_retry_does_not_double_record(self):
        store = fresh_store()
        # Find a seed where the human can finish round 1 with a dudo call.
        st = engine.new_game(store, 1986)
        gid = st["game_id"]
        guard = 0
        while st["phase"] == "bidding" and st["turn"] == "human" and st["bid"] is None and guard < 5:
            guard += 1
            engine.human_bid(store, st, 1, 1)
            store.save(st)
        self.assertEqual(st["phase"], "bidding")
        real_pages = store.box.pages
        calls = {"n": 0}

        def flaky_pages(game_id):
            calls["n"] += 1
            # Fail the first read that happens after the result page was uploaded.
            if any(p.get("kind") == "round_result" for p in real_pages(game_id)) and calls["n"] < 50 and not calls.get("failed"):
                calls["failed"] = True
                raise BoxGatewayError("simulated Box read failure right after the write")
            return real_pages(game_id)

        store.box.pages = flaky_pages
        failed = False
        try:
            if st["bid"] is None:
                engine.human_bid(store, st, 2, 2)
            else:
                engine.human_dudo(store, st)
        except BoxGatewayError:
            failed = True
        self.assertTrue(failed, "the simulated read failure should surface")
        # The request failed before the state was saved, so the client retries: reload from disk.
        st = store.load(gid)
        if st["bid"] is None:
            engine.human_bid(store, st, 2, 2)
        else:
            engine.human_dudo(store, st)
        store.save(st)
        store.box.pages = real_pages
        results = [p for p in store.box.pages(gid) if p.get("kind") == "round_result"]
        keys = [(p["round_number"], p["attempt"]) for p in results]
        self.assertEqual(len(keys), len(set(keys)), f"duplicate round pages: {[p['_file'] for p in results]}")

    def test_audit_counts_duplicate_round_page_once(self):
        state = {"scores": {"human": 1, "dudo": 0}}
        pages = [
            {"kind": "round_result", "round_number": 1, "attempt": 0, "winner": "human"},
            {"kind": "round_result", "round_number": 1, "attempt": 0, "winner": "human"},
        ]
        report = audit_game(state, pages)
        self.assertEqual(report["box_score"], {"human": 1, "dudo": 0})
        self.assertEqual(report["opinion"], "clean")


class ServerLockTests(unittest.TestCase):
    def test_double_click_same_game_is_serialized(self):
        data = Path(tempfile.mkdtemp(prefix="dudo-lock-"))
        httpd = server.serve("127.0.0.1", 0, data)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            def post(path, body):
                r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(),
                                           method="POST", headers={"Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(r) as resp:
                        return resp.status, json.loads(resp.read())
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read())

            code, v = post("/api/new", {"seed": 1986})
            gid = v["game_id"]
            # Slow the engine so two concurrent clicks overlap unless serialized.
            orig = engine.human_bid
            active = {"now": 0, "max": 0}
            guard = threading.Lock()

            def slow_bid(store, state, q, f):
                with guard:
                    active["now"] += 1
                    active["max"] = max(active["max"], active["now"])
                try:
                    time.sleep(0.2)
                    return orig(store, state, q, f)
                finally:
                    with guard:
                        active["now"] -= 1
            engine.human_bid = slow_bid
            results = []
            try:
                ts = [threading.Thread(target=lambda: results.append(post("/api/bid", {"game_id": gid, "quantity": 1, "face": 1}))) for _ in range(2)]
                for t in ts:
                    t.start()
                for t in ts:
                    t.join()
            finally:
                engine.human_bid = orig
            self.assertEqual(active["max"], 1, "same-game requests overlapped")
            codes = sorted(c for c, _ in results)
            self.assertEqual(codes, [200, 400])
            store = engine.GameStore(data)
            results_pages = [p for p in store.box.pages(gid) if p.get("kind") == "round_result"]
            keys = [(p["round_number"], p["attempt"]) for p in results_pages]
            self.assertEqual(len(keys), len(set(keys)))
        finally:
            httpd.shutdown()

    def test_verify_box_records_real_refusal(self):
        data = Path(tempfile.mkdtemp(prefix="dudo-verify-"))
        store = engine.GameStore(data)
        st = play_to_end(store, 1986)
        view = engine.public_view(store, st)
        self.assertIsNone(view["box_proof"]["overwrite_proof"])
        proof = engine.verify_box_overwrite(store, st)
        self.assertEqual(proof["status"], 409)
        self.assertTrue(proof["refused"])
        view = engine.public_view(store, st)
        self.assertEqual(view["box_proof"]["overwrite_proof"]["status"], 409)
        results = [p for p in store.box.pages(st["game_id"]) if p.get("kind") == "round_result"]
        self.assertEqual(results[0]["_file"], proof["file"])


class GeminiRetryTests(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in LIVE_VARS}

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def run_with(self, statuses):
        calls = {"n": 0}

        def fake(own, bid, timeout=30.0):
            i = calls["n"]
            calls["n"] += 1
            status = statuses[min(i, len(statuses) - 1)]
            if status != 200:
                raise opponent.GeminiError(f"Gemini HTTP {status}", status=status)
            return {"action": "raise", "quantity": 2, "face": 3, "reason": "ok"}, {
                "model": "gemini-3.5-flash-lite", "latency_ms": 5.0, "tokens": {"input": 10, "output": 2, "total": 12}}
        orig = opponent.call_gemini
        orig_sleep = opponent.time.sleep
        opponent.call_gemini = fake
        opponent.time.sleep = lambda s: None
        os.environ["GOOGLE_GEMINI_BASE_URL"] = "http://127.0.0.1:9/fake"
        try:
            mv = opponent.decide_turn([1, 2, 3, 4, 5], None, random.Random(1))
        finally:
            opponent.call_gemini = orig
            opponent.time.sleep = orig_sleep
        return mv, calls["n"]

    def test_single_503_then_success(self):
        mv, n = self.run_with([503, 200])
        self.assertEqual(n, 2)
        self.assertFalse(mv["fallback"])
        self.assertEqual(mv["retries"], 1)

    def test_persistent_429_strict_raises_after_one_retry(self):
        os.environ["DUDO_STRICT_LIVE"] = "1"
        with self.assertRaises(opponent.GeminiError):
            self.run_with([429, 429])

    def test_persistent_503_falls_back_when_not_strict(self):
        os.environ.pop("DUDO_STRICT_LIVE", None)
        mv, n = self.run_with([503, 503])
        self.assertEqual(n, 2)
        self.assertTrue(mv["fallback"])

    def test_404_is_not_retried(self):
        os.environ.pop("DUDO_STRICT_LIVE", None)
        mv, n = self.run_with([404, 200])
        self.assertEqual(n, 1)
        self.assertTrue(mv["fallback"])


if __name__ == "__main__":
    unittest.main()
