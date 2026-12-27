"""One Python web service for DUDO. Standard library only. State on disk.

Run: python3 server.py            (http://127.0.0.1:8787)
     python3 server.py --port 9000
"""
from __future__ import annotations

import argparse
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import engine
import opponent
import telemetry
from game import IllegalMove

STATIC = Path(__file__).resolve().parent / "static"
TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8", ".js": "application/javascript; charset=utf-8"}

# One lock per game. ThreadingHTTPServer runs each request on its own thread, so
# two fast clicks on the same game would otherwise load, change and save the
# same state concurrently. Requests for different games do not block each other.
_game_locks: dict[str, threading.Lock] = {}
_game_locks_guard = threading.Lock()


def load_game(store: engine.GameStore, gid: str) -> dict:
    """Load a game; if it was rebuilt after a Sprite rewind restore, let DUDO
    open the replayed round when DUDO is the starter."""
    state = store.load(gid)
    if state.pop("_recovered_after_rewind", False):
        if state["phase"] == "bidding" and state["turn"] == "dudo":
            engine.resume_after_rewind(store, state)
        store.save(state)
    return state


def game_lock(game_id: str) -> threading.Lock:
    with _game_locks_guard:
        lock = _game_locks.get(game_id)
        if lock is None:
            lock = threading.Lock()
            _game_locks[game_id] = lock
        return lock


def make_handler(store: engine.GameStore):
    class Handler(BaseHTTPRequestHandler):
        server_version = "DUDO/0.1"

        def log_message(self, fmt, *args):
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, payload: dict) -> None:
            self._send(code, json.dumps(payload).encode(), "application/json")

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            if n > 10000:
                raise ValueError("body too large")
            return json.loads(self.rfile.read(n) or b"{}")

        def do_GET(self):
            url = urlparse(self.path)
            if url.path in ("/", "/index.html"):
                return self._file("index.html")
            if url.path.startswith("/static/"):
                return self._file(url.path[len("/static/"):])
            if url.path == "/api/state":
                gid = parse_qs(url.query).get("game_id", [""])[0]
                try:
                    with game_lock(gid):
                        state = load_game(store, gid)
                        return self._json(200, engine.public_view(store, state))
                except KeyError:
                    return self._json(404, {"error": "Unknown game."})
                except Exception as exc:
                    logging.getLogger("dudo").exception("state request failed")
                    telemetry.capture_exception(exc)
                    return self._json(502, {"error": f"Live backend error: {type(exc).__name__}: {exc}"[:300]})
            if url.path == "/healthz":
                return self._json(200, health(store))
            return self._json(404, {"error": "Not found."})

        def _file(self, name: str) -> None:
            path = (STATIC / name).resolve()
            if STATIC.resolve() not in path.parents or not path.is_file():
                return self._json(404, {"error": "Not found."})
            self._send(200, path.read_bytes(), TYPES.get(path.suffix, "application/octet-stream"))

        def do_POST(self):
            url = urlparse(self.path)
            try:
                body = self._body()
            except (ValueError, json.JSONDecodeError):
                return self._json(400, {"error": "Bad request body."})
            try:
                if url.path == "/api/new":
                    seed = body.get("seed")
                    if seed in ("", None):
                        seed = None
                    else:
                        seed = int(seed)
                    state = engine.new_game(store, seed)
                    return self._json(200, engine.public_view(store, state))
                if url.path in ("/api/bid", "/api/dudo", "/api/next", "/api/verify-box"):
                    gid = str(body.get("game_id", ""))
                    with game_lock(gid):
                        state = load_game(store, gid)
                        if url.path == "/api/verify-box":
                            try:
                                engine.verify_box_overwrite(store, state)
                            except IllegalMove as exc:
                                view = engine.public_view(store, state)
                                view["error"] = str(exc)
                                return self._json(400, view)
                            return self._json(200, engine.public_view(store, state))
                        try:
                            if url.path == "/api/bid":
                                engine.human_bid(store, state, body.get("quantity"), body.get("face"))
                            elif url.path == "/api/dudo":
                                engine.human_dudo(store, state)
                            else:
                                engine.next_round(store, state)
                        except IllegalMove as exc:
                            store.save(state)  # keep the illegal-move record for the trace
                            view = engine.public_view(store, state)
                            view["error"] = str(exc)
                            return self._json(400, view)
                        store.save(state)
                        return self._json(200, engine.public_view(store, state))
            except KeyError:
                return self._json(404, {"error": "Unknown game."})
            except Exception as exc:  # Box/Sprite/Gemini failure: answer JSON, keep the server up
                logging.getLogger("dudo").exception("request failed")
                telemetry.capture_exception(exc)
                return self._json(502, {"error": f"Live backend error: {type(exc).__name__}: {exc}"[:300]})
            except (TypeError, ValueError):
                return self._json(400, {"error": "Bad request."})
            return self._json(404, {"error": "Not found."})

    return Handler


def health(store: engine.GameStore) -> dict:
    return {
        "ok": True,
        "model": opponent.model_name(),
        "model_backend": "gemini" if opponent.live_enabled() else "local-stub",
        "box_backend": store.box.backend,
        "trace_backend": store.traces.backend,
        "checkpoint_backend": store.checkpoints.backend,
        "sentry_enabled": telemetry.sentry_enabled(),
        "strict_live": telemetry.strict_live(),
    }


def serve(host: str = "127.0.0.1", port: int = 8787, data_dir: Path | None = None) -> ThreadingHTTPServer:
    store = engine.GameStore(data_dir)
    return ThreadingHTTPServer((host, port), make_handler(store))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8787)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO)
    telemetry.init_sentry()
    httpd = serve(args.host, args.port)
    h = health(engine.GameStore())
    print(f"DUDO on http://{args.host}:{args.port} (model {h['model']}, box {h['box_backend']}, "
          f"checkpoints {h['checkpoint_backend']}, traces {h['trace_backend']}, sentry {h['sentry_enabled']})")
    httpd.serve_forever()
