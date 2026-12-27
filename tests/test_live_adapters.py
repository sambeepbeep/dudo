"""Tests for the live adapters, run against local fakes only (no real network).

Each test sets the live env var, points it at a fake on 127.0.0.1 or a fake
sprite-env runner, and restores the environment afterwards.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import engine  # noqa: E402
import opponent  # noqa: E402
import server  # noqa: E402
from stores import BoxGatewayScorebook, BoxOverwriteError, SpriteCheckpointStore, SpriteCheckpointError  # noqa: E402

LIVE_VARS = ["GOOGLE_GEMINI_BASE_URL", "GEMINI_API_KEY", "DUDO_GEMINI_MODEL", "BOX_GATEWAY_URL",
             "SENTRY_DSN", "DUDO_CHECKPOINT_BACKEND", "DUDO_STRICT_LIVE"]


class EnvCase(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in LIVE_VARS}
        for k in LIVE_VARS:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class FakeGemini(BaseHTTPRequestHandler):
    reply = {"action": "raise", "quantity": 2, "face": 3, "reason": "Two threes, easy."}
    status = 200
    seen = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n))
        FakeGemini.seen.append({"path": self.path, "key": self.headers.get("x-goog-api-key"), "body": body})
        if FakeGemini.status != 200:
            self.send_response(FakeGemini.status)
            self.end_headers()
            self.wfile.write(b'{"error": "quota"}')
            return
        out = {
            "candidates": [{"content": {"parts": [{"text": json.dumps(FakeGemini.reply)}]}}],
            "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 18, "totalTokenCount": 138},
            "modelVersion": "gemini-3.5-flash-lite",
        }
        raw = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class FakeBox(BaseHTTPRequestHandler):
    folders = {}   # id -> name
    files = {}     # folder id -> {name: bytes}
    next_id = 100
    uploads = []

    def log_message(self, *a):
        pass

    def _send(self, code, payload):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        u = urlparse(self.path)
        parts = u.path.strip("/").split("/")
        if len(parts) == 4 and parts[:2] == ["2.0", "folders"] and parts[3] == "items":
            fid = parts[2]
            entries = []
            if fid == "0":
                entries = [{"id": i, "name": n, "type": "folder"} for i, n in FakeBox.folders.items()]
            else:
                entries = [{"id": f"{fid}:{n}", "name": n, "type": "file"} for n in FakeBox.files.get(fid, {})]
            return self._send(200, {"entries": entries, "total_count": len(entries)})
        if len(parts) == 4 and parts[:2] == ["2.0", "files"] and parts[3] == "content":
            fid, name = parts[2].split(":", 1)
            return self._send(200, FakeBox.files[fid][name])
        return self._send(404, {"error": u.path})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        if self.path == "/2.0/folders":
            data = json.loads(body)
            for i, nm in FakeBox.folders.items():
                if nm == data["name"]:
                    return self._send(409, {"context_info": {"conflicts": [{"id": i}]}})
            FakeBox.next_id += 1
            fid = str(FakeBox.next_id)
            FakeBox.folders[fid] = data["name"]
            FakeBox.files[fid] = {}
            return self._send(201, {"id": fid, "name": data["name"]})
        if self.path == "/upload/files/content":
            ctype = self.headers.get("Content-Type")
            boundary = ctype.split("boundary=")[1].encode()
            chunks = body.split(b"--" + boundary)
            attrs = None
            content = None
            for c in chunks:
                if b'name="attributes"' in c:
                    attrs = json.loads(c.split(b"\r\n\r\n", 1)[1].strip())
                elif b'name="file"' in c:
                    content = c.split(b"\r\n\r\n", 1)[1]
                    if content.endswith(b"\r\n"):
                        content = content[:-2]
            fid = attrs["parent"]["id"]
            if attrs["name"] in FakeBox.files[fid]:
                return self._send(409, {"code": "item_name_in_use"})
            FakeBox.files[fid][attrs["name"]] = content
            FakeBox.uploads.append(attrs["name"])
            return self._send(201, {"entries": [{"id": "f"}]})
        return self._send(404, {"error": self.path})


def start(handler):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


class GeminiLiveTests(EnvCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd, cls.url = start(FakeGemini)

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def test_live_move_records_model_tokens_latency(self):
        os.environ["GOOGLE_GEMINI_BASE_URL"] = self.url + "/"
        FakeGemini.status = 200
        FakeGemini.reply = {"action": "raise", "quantity": 2, "face": 3, "reason": "Two threes."}
        import random
        mv = opponent.decide_turn([3, 3, 1, 5, 6], None, random.Random(1))
        self.assertEqual(mv["action"], "raise")
        self.assertEqual((mv["quantity"], mv["face"]), (2, 3))
        self.assertEqual(mv["talk"], "Two threes.")
        self.assertEqual(mv["tokens"], {"input": 120, "output": 18, "total": 138})
        self.assertEqual(mv["model"], "gemini-3.5-flash-lite")
        self.assertGreaterEqual(mv["latency_ms"], 0)
        seen = FakeGemini.seen[-1]
        self.assertEqual(seen["path"], "/v1beta/models/gemini-3.5-flash-lite:generateContent")
        self.assertEqual(seen["key"], "sprites")

    def test_model_env_and_key_override(self):
        os.environ["GOOGLE_GEMINI_BASE_URL"] = self.url
        os.environ["DUDO_GEMINI_MODEL"] = "gemini-2.5-flash-lite"
        os.environ["GEMINI_API_KEY"] = "k-test"
        import random
        opponent.decide_turn([3, 3, 1, 5, 6], None, random.Random(1))
        self.assertEqual(FakeGemini.seen[-1]["path"], "/v1beta/models/gemini-2.5-flash-lite:generateContent")
        self.assertEqual(FakeGemini.seen[-1]["key"], "k-test")

    def test_illegal_model_bid_strict_raises_otherwise_falls_back(self):
        import random
        os.environ["GOOGLE_GEMINI_BASE_URL"] = self.url
        FakeGemini.status = 200
        FakeGemini.reply = {"action": "raise", "quantity": 1, "face": 1, "reason": "low"}
        bid = {"player": "human", "quantity": 3, "face": 2}
        os.environ["DUDO_STRICT_LIVE"] = "1"
        with self.assertRaises(opponent.GeminiError):
            opponent.decide_turn([3, 3, 1, 5, 6], bid, random.Random(1))
        os.environ.pop("DUDO_STRICT_LIVE")
        mv = opponent.decide_turn([3, 3, 1, 5, 6], bid, random.Random(1))
        self.assertTrue(mv["fallback"])
        self.assertEqual(mv["model"], "local-stub")

    def test_http_error_strict_raises(self):
        import random
        os.environ["GOOGLE_GEMINI_BASE_URL"] = self.url
        os.environ["DUDO_STRICT_LIVE"] = "1"
        FakeGemini.status = 429
        try:
            with self.assertRaises(opponent.GeminiError):
                opponent.decide_turn([1, 2, 3, 4, 5], None, random.Random(1))
        finally:
            FakeGemini.status = 200

    def test_unset_uses_stub(self):
        import random
        mv = opponent.decide_turn([1, 2, 3, 4, 5], None, random.Random(1))
        self.assertEqual(mv["model"], "local-stub")
        self.assertEqual(mv["tokens"], 0)


class BoxGatewayTests(EnvCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd, cls.url = start(FakeBox)

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def test_game_writes_and_reads_rules_from_box(self):
        os.environ["BOX_GATEWAY_URL"] = self.url
        store = engine.GameStore(Path(tempfile.mkdtemp(prefix="dudo-box-")))
        self.assertEqual(store.box.backend, "box-gateway")
        st = engine.new_game(store, 1986)
        gid = st["game_id"]
        self.assertIn(f"dudo-{gid}", FakeBox.folders.values())
        self.assertEqual(store.box.rewind_limit(gid), 1)
        pages = store.box.pages(gid)
        self.assertEqual(pages[0]["_file"], "000-rules.json")
        with self.assertRaises(BoxOverwriteError):
            store.box.write_new(gid, "000-rules", {"kind": "rules"})
        self.assertEqual(server.health(store)["box_backend"], "box-gateway")


class FakeSprite:
    def __init__(self):
        self.n = 0
        self.calls = []

    def __call__(self, args):
        self.calls.append(list(args))
        if args[:2] == ["checkpoints", "create"]:
            self.n += 1
            return f"Checkpoint v{self.n} created\n"
        if args[:2] == ["checkpoints", "list"]:
            return "".join(f"v{i}  checkpoint\n" for i in range(1, self.n + 1))
        if args[:2] == ["checkpoints", "restore"]:
            return "restored\n"
        raise AssertionError(args)


class SpriteCheckpointTests(EnvCase):
    def test_sprite_backend_calls_sprite_env(self):
        root = Path(tempfile.mkdtemp(prefix="dudo-sprite-"))
        fake = FakeSprite()
        ck = SpriteCheckpointStore(root, runner=fake)
        cid = ck.create("g1", "round-1-deal-1", {"scores": {"human": 0, "dudo": 0}})
        self.assertEqual(ck.restore("g1", cid)["scores"], {"human": 0, "dudo": 0})
        self.assertIn(["checkpoints", "create"], fake.calls)
        self.assertIn(["checkpoints", "restore", "v1"], fake.calls)
        self.assertEqual(ck.sprite_list(), ["v1"])
        with self.assertRaises(SpriteCheckpointError):
            ck.restore("g1", "missing")

    def test_sprite_json_local_id_parsing(self):
        root = Path(tempfile.mkdtemp(prefix="dudo-sprite-json-"))
        calls = []
        def runner(args):
            calls.append(list(args))
            if args[:2] == ["checkpoints", "list"]:
                return json.dumps({"checkpoints": [{"id": "cp:abc:v1", "local_id": "v1"}]})
            if args[:2] == ["checkpoints", "create"]:
                return json.dumps({
                    "checkpoint_id": "cp:abc:v2",
                    "drives": [{"id": "cp:abc:v2", "local_id": "v2"}],
                    "id": "cp:abc:v2",
                    "type": "checkpoint",
                })
            if args[:2] == ["checkpoints", "restore"]:
                return ""
            raise AssertionError(args)
        ck = SpriteCheckpointStore(root, runner=runner)
        cid = ck.create("g2", "round-1", {"scores": {"human": 0, "dudo": 0}})
        self.assertEqual(ck._index[f"g2/{cid}"], "v2")
        ck.restore("g2", cid)
        self.assertIn(["checkpoints", "restore", "v2"], calls)

    def test_default_backend_is_local(self):
        store = engine.GameStore(Path(tempfile.mkdtemp(prefix="dudo-local-")))
        h = server.health(store)
        self.assertEqual(h["checkpoint_backend"], "local-disk-stub")
        self.assertEqual(h["trace_backend"], "local-jsonl-stub")
        self.assertFalse(h["sentry_enabled"])
        os.environ["DUDO_CHECKPOINT_BACKEND"] = "sprite"
        store2 = engine.GameStore(Path(tempfile.mkdtemp(prefix="dudo-spr-")))
        self.assertEqual(store2.checkpoints.backend, "sprite-env")


if __name__ == "__main__":
    unittest.main()
