"""Local stand-ins for the Sprite checkpoint folder, the Box scorebook and Sentry traces.

The classes below are the offline stubs and stay the default. When the matching
environment variable is set, the live adapters further down are used instead:

- BOX_GATEWAY_URL          -> BoxGatewayScorebook (Fly Box connector gateway)
- DUDO_CHECKPOINT_BACKEND=sprite -> SpriteCheckpointStore (sprite-env checkpoints)
- SENTRY_DSN               -> traces are also sent to Sentry (see telemetry.py)

Each stub class has the small interface the live adapter implements:

- CheckpointStore: create(label) -> id, restore(id), list(). Mirrors
  "sprite-env checkpoints create/restore" with copies on local disk.
- BoxScorebook: new file per round or rewind, never overwrite (the free Box plan
  keeps a single version). The rewind limit is read back from Box.
- TraceLog: one trace per round, game number as conversation id. Records timings,
  legality, odds, claimed score vs Box score, tokens.
"""
from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

import telemetry


def _atomic_write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True))
    os.replace(tmp, path)


class CheckpointStore:
    backend = "local-disk-stub"

    def __init__(self, root: Path):
        self.root = Path(root)

    def create(self, game_id: str, label: str, state: dict) -> str:
        with telemetry.span("gen_ai.execute_tool", "checkpoint_create", {"game_id": game_id, "label": label, "gen_ai.tool.name": "sprite.checkpoint_create", "dudo.checkpoint_backend": self.backend}):
            return self._create(game_id, label, state)

    def _create(self, game_id: str, label: str, state: dict) -> str:
        folder = self.root / game_id
        folder.mkdir(parents=True, exist_ok=True)
        n = len(list(folder.glob("*.json"))) + 1
        cid = f"ckpt-{n:03d}-{label}"
        _atomic_write(folder / f"{cid}.json", {"id": cid, "label": label, "created": time.time(), "state": state})
        return cid

    def restore(self, game_id: str, cid: str) -> dict:
        with telemetry.span("gen_ai.execute_tool", "checkpoint_restore", {"game_id": game_id, "checkpoint": cid, "gen_ai.tool.name": "sprite.checkpoint_restore", "dudo.checkpoint_backend": self.backend}):
            return self._restore(game_id, cid)

    def _restore(self, game_id: str, cid: str) -> dict:
        path = self.root / game_id / f"{cid}.json"
        if not path.exists():
            raise FileNotFoundError(cid)
        return copy.deepcopy(json.loads(path.read_text())["state"])

    def list(self, game_id: str) -> list[str]:
        folder = self.root / game_id
        if not folder.exists():
            return []
        return sorted(p.stem for p in folder.glob("*.json"))


class BoxOverwriteError(Exception):
    pass


class BoxScorebook:
    """Append-only scorebook. A write to an existing name is refused."""

    backend = "local-disk-stub"

    def __init__(self, root: Path):
        self.root = Path(root)

    def write_new(self, game_id: str, name: str, payload: dict) -> Path:
        with telemetry.span("gen_ai.execute_tool", f"box.upload_page {name}.json", {"game_id": game_id, "gen_ai.tool.name": "box.upload_page", "dudo.box_file": f"{name}.json", "dudo.box_backend": self.backend}):
            return self._write_new(game_id, name, payload)

    def _write_new(self, game_id: str, name: str, payload: dict) -> Path:
        folder = self.root / game_id
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{name}.json"
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            raise BoxOverwriteError(f"Box stub refuses to overwrite {path.name}")
        with os.fdopen(fd, "w") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
        return path

    def pages(self, game_id: str) -> list[dict]:
        with telemetry.span("gen_ai.execute_tool", "box.list_pages", {"game_id": game_id, "gen_ai.tool.name": "box.list_pages", "dudo.box_backend": self.backend}):
            return self._pages(game_id)

    def _pages(self, game_id: str) -> list[dict]:
        folder = self.root / game_id
        if not folder.exists():
            return []
        out = []
        for p in sorted(folder.glob("*.json")):
            page = json.loads(p.read_text())
            page["_file"] = p.name
            out.append(page)
        return out

    def rewind_limit(self, game_id: str) -> int:
        for page in self.pages(game_id):
            if page.get("kind") == "rules":
                return int(page["rewind_limit"])
        return 0

    def verify_overwrite_refused(self, game_id: str, fname: str) -> dict:
        """Really try to overwrite an existing page and report whether it was refused."""
        path = self.root / game_id / fname
        with telemetry.span("gen_ai.execute_tool", f"box.verify_409 {fname}", {"game_id": game_id, "gen_ai.tool.name": "box.verify_409", "dudo.box_file": fname}):
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            except FileExistsError:
                return {"file": fname, "status": 409, "code": "item_name_in_use", "refused": True,
                        "body": "local Box stub refused to overwrite an existing page", "backend": self.backend}
            os.close(fd)
            path.unlink()
            return {"file": fname, "status": 201, "code": None, "refused": False, "body": "", "backend": self.backend}


class TraceLog:
    backend = "local-jsonl-stub"
    sentry = False

    def __init__(self, root: Path):
        self.root = Path(root)

    def record(self, game_id: str, trace: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        trace = dict(trace)
        trace["conversation_id"] = game_id
        trace["backend"] = self.backend
        with open(self.root / f"{game_id}.jsonl", "a") as fh:
            fh.write(json.dumps(trace, sort_keys=True) + "\n")
        if self.sentry:
            try:
                telemetry.capture_trace(trace)
            except Exception as exc:  # never break a game because Sentry failed
                telemetry.log.error("Sentry trace send failed: %s", exc)
                if telemetry.strict_live():
                    raise

    def traces(self, game_id: str) -> list[dict]:
        path = self.root / f"{game_id}.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# Live adapters
# ---------------------------------------------------------------------------

class BoxGatewayError(Exception):
    pass


class BoxGatewayScorebook:
    """Scorebook stored in Box through the Fly Sprites Box connector gateway.

    BOX_GATEWAY_URL is the connector base, e.g.
    http://sprite.internal/v1/gateway/box/<connection_id>
    The gateway adds the Box credential, so no Box token is held here.

    Layout: one folder "dudo-<game_id>" per game under the Box root folder "0".
    Pages are uploaded as new files and never overwritten: before each upload the
    folder is listed, and Box itself answers 409 if the name already exists.
    A local mirror under ./data/box keeps the same pages for reloads and debugging;
    reads of the rules page come from Box.
    """

    backend = "box-gateway"

    def __init__(self, gateway_url: str, mirror_root: Path, timeout: float = 20.0):
        self.base = gateway_url.rstrip("/")
        self.mirror = BoxScorebook(mirror_root)
        self.timeout = timeout
        self._folders: dict[str, str] = {}

    # -- HTTP helpers -------------------------------------------------------
    def _request(self, method: str, path: str, body: bytes | None = None, headers: dict | None = None):
        url = self.base + path
        req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()
        except urllib.error.URLError as exc:
            telemetry.capture_exception(exc)
            raise BoxGatewayError(f"Box gateway unreachable for {method} {path}: {exc.reason}") from exc

    def _json(self, method: str, path: str, payload: dict | None = None):
        body = json.dumps(payload).encode() if payload is not None else None
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        status, raw = self._request(method, path, body, headers)
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            data = {"raw": raw[:300].decode("utf-8", "replace")}
        return status, data

    # -- folders ------------------------------------------------------------
    def _find_folder(self, name: str) -> str | None:
        offset = 0
        while True:
            status, data = self._json("GET", f"/2.0/folders/0/items?fields=id,name,type&limit=1000&offset={offset}")
            if status != 200:
                raise BoxGatewayError(f"Box list root failed: HTTP {status} {data}")
            entries = data.get("entries", [])
            for e in entries:
                if e.get("type") == "folder" and e.get("name") == name:
                    return str(e["id"])
            offset += len(entries)
            if not entries or offset >= int(data.get("total_count", 0)):
                return None

    def _folder(self, game_id: str, create: bool) -> str | None:
        if game_id in self._folders:
            return self._folders[game_id]
        name = f"dudo-{game_id}"
        found = self._find_folder(name)
        if found is None and create:
            status, data = self._json("POST", "/2.0/folders", {"name": name, "parent": {"id": "0"}})
            if status in (200, 201):
                found = str(data["id"])
            elif status == 409:
                conflicts = (data.get("context_info") or {}).get("conflicts") or []
                found = str(conflicts[0]["id"]) if conflicts else self._find_folder(name)
            else:
                raise BoxGatewayError(f"Box create folder {name} failed: HTTP {status} {data}")
        if found is not None:
            self._folders[game_id] = found
        return found

    def _items(self, folder_id: str) -> list[dict]:
        out: list[dict] = []
        offset = 0
        while True:
            status, data = self._json("GET", f"/2.0/folders/{folder_id}/items?fields=id,name,type&limit=1000&offset={offset}")
            if status != 200:
                raise BoxGatewayError(f"Box list folder {folder_id} failed: HTTP {status} {data}")
            entries = data.get("entries", [])
            out.extend(e for e in entries if e.get("type") == "file")
            offset += len(entries)
            if not entries or offset >= int(data.get("total_count", 0)):
                return out

    # -- scorebook interface ------------------------------------------------
    def write_new(self, game_id: str, name: str, payload: dict) -> str:
        fname = f"{name}.json"
        with telemetry.span("gen_ai.execute_tool", f"box.upload_page {fname}", {"game_id": game_id, "gen_ai.tool.name": "box.upload_page", "dudo.box_file": fname}) as sp:
            folder_id = self._folder(game_id, create=True)
            if any(e.get("name") == fname for e in self._items(folder_id)):
                raise BoxOverwriteError(f"Box already has {fname} for {game_id}; refusing to overwrite")
            content = json.dumps(payload, indent=2, sort_keys=True).encode()
            boundary = "dudo" + uuid.uuid4().hex
            attrs = json.dumps({"name": fname, "parent": {"id": folder_id}})
            body = (
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"attributes\"\r\n\r\n{attrs}\r\n"
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{fname}\"\r\n"
                f"Content-Type: application/json\r\n\r\n"
            ).encode() + content + f"\r\n--{boundary}--\r\n".encode()
            status, raw = self._request("POST", "/upload/files/content", body,
                                        {"Content-Type": f"multipart/form-data; boundary={boundary}"})
            telemetry.set_span_data(sp, {"http.status_code": status})
            if status == 409:
                raise BoxOverwriteError(f"Box refused {fname} for {game_id}: name already exists (409)")
            if status not in (200, 201):
                err = BoxGatewayError(f"Box upload {fname} failed: HTTP {status} {raw[:300]!r}")
                telemetry.capture_exception(err)
                raise err
            telemetry.breadcrumb("box", f"uploaded {fname}", {"game_id": game_id, "kind": payload.get("kind")})
        try:
            self.mirror.write_new(game_id, name, payload)
        except BoxOverwriteError:
            pass
        return f"box:{folder_id}/{fname}"

    def _download(self, file_id: str) -> dict:
        status, raw = self._request("GET", f"/2.0/files/{file_id}/content", None, {"Accept": "application/json"})
        if status != 200:
            raise BoxGatewayError(f"Box download {file_id} failed: HTTP {status}")
        return json.loads(raw)

    def pages(self, game_id: str) -> list[dict]:
        with telemetry.span("gen_ai.execute_tool", "box.list_pages", {"game_id": game_id, "gen_ai.tool.name": "box.list_pages"}):
            folder_id = self._folder(game_id, create=False)
            if folder_id is None:
                return []
            out = []
            for e in sorted(self._items(folder_id), key=lambda x: x.get("name", "")):
                if not str(e.get("name", "")).endswith(".json"):
                    continue
                page = self._download(str(e["id"]))
                page["_file"] = e["name"]
                out.append(page)
            return out

    def verify_overwrite_refused(self, game_id: str, fname: str) -> dict:
        """Really try to upload over an existing Box page and report Box's answer.

        The normal write_new() refuses locally before uploading when the name is
        listed, so this sends the duplicate upload itself and records the HTTP
        status and body Box returns (409 item_name_in_use when refused).
        """
        with telemetry.span("gen_ai.execute_tool", f"box.verify_409 {fname}", {"game_id": game_id, "gen_ai.tool.name": "box.verify_409", "dudo.box_file": fname}) as sp:
            folder_id = self._folder(game_id, create=False)
            if folder_id is None:
                raise BoxGatewayError(f"no Box folder for {game_id}")
            content = json.dumps({"kind": "overwrite_attempt", "note": "DUDO proof: this overwrite must be refused"}).encode()
            boundary = "dudo" + uuid.uuid4().hex
            attrs = json.dumps({"name": fname, "parent": {"id": folder_id}})
            body = (
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"attributes\"\r\n\r\n{attrs}\r\n"
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{fname}\"\r\n"
                f"Content-Type: application/json\r\n\r\n"
            ).encode() + content + f"\r\n--{boundary}--\r\n".encode()
            status, raw = self._request("POST", "/upload/files/content", body,
                                        {"Content-Type": f"multipart/form-data; boundary={boundary}"})
            text = raw[:600].decode("utf-8", "replace")
            code = None
            try:
                code = json.loads(raw).get("code")
            except (json.JSONDecodeError, AttributeError):
                pass
            telemetry.set_span_data(sp, {"http.status_code": status, "dudo.box_code": code or ""})
            telemetry.breadcrumb("box", f"overwrite attempt on {fname}: HTTP {status}", {"game_id": game_id, "status": status})
            return {"file": fname, "status": status, "code": code, "refused": status == 409,
                    "body": text, "backend": self.backend}

    def rewind_limit(self, game_id: str) -> int:
        folder_id = self._folder(game_id, create=False)
        if folder_id is None:
            return 0
        for e in self._items(folder_id):
            if e.get("name") == "000-rules.json":
                return int(self._download(str(e["id"]))["rewind_limit"])
        return 0


class SpriteCheckpointError(Exception):
    pass


class SpriteCheckpointStore:
    """Checkpoints through `sprite-env checkpoints` inside a Sprite.

    The game-state snapshot is written to local disk first (same format as the
    stub) so it is part of the filesystem the Sprite checkpoint captures, and so
    restore() can hand the round-start state back to the engine. The Sprite
    checkpoint id is kept in an in-memory map and in an index file outside the
    game folders.
    """

    backend = "sprite-env"

    def __init__(self, root: Path, runner=None, binary: str = "sprite-env"):
        self.local = CheckpointStore(root)
        self.root = Path(root)
        self.binary = binary
        self.runner = runner or self._run
        self.index_path = self.root / "sprite-index.json"
        self._index: dict[str, str] = {}
        if self.index_path.exists():
            try:
                self._index = json.loads(self.index_path.read_text())
            except json.JSONDecodeError:
                self._index = {}

    def _run(self, args: list[str]) -> str:
        try:
            proc = subprocess.run([self.binary, *args], capture_output=True, text=True, timeout=120)
        except FileNotFoundError as exc:
            raise SpriteCheckpointError(f"{self.binary} not found; sprite checkpoints only work inside a Sprite") from exc
        except subprocess.TimeoutExpired as exc:
            raise SpriteCheckpointError(f"{self.binary} {' '.join(args)} timed out") from exc
        if proc.returncode != 0:
            raise SpriteCheckpointError(f"{self.binary} {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}")
        return proc.stdout

    def _save_index(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.index_path.write_text(json.dumps(self._index, indent=2, sort_keys=True))

    @staticmethod
    def _local_id(raw: str) -> str:
        # sprite-env restore expects the short local_id (e.g. "v2"), not "cp:...:v2".
        m = re.search(r"(?:^|:)(v\d+)$", raw.strip())
        return m.group(1) if m else raw.strip()

    @classmethod
    def _parse_id(cls, output: str) -> str | None:
        try:
            data = json.loads(output)
            if isinstance(data, dict):
                if data.get("local_id"):
                    return str(data["local_id"])
                for drv in data.get("drives") or []:
                    if isinstance(drv, dict) and drv.get("local_id"):
                        return str(drv["local_id"])
                for k in ("id", "checkpoint_id", "version"):
                    if data.get(k):
                        return cls._local_id(str(data[k]))
        except (json.JSONDecodeError, TypeError):
            pass
        m = re.search(r"\b(v\d+)\b", output)
        return m.group(1) if m else None

    def sprite_list(self) -> list[str]:
        out = self.runner(["checkpoints", "list"])
        try:
            data = json.loads(out)
            if isinstance(data, dict) and isinstance(data.get("checkpoints"), list):
                ids = []
                for c in data["checkpoints"]:
                    if isinstance(c, dict):
                        cid = c.get("local_id") or c.get("id") or c.get("checkpoint_id")
                        if cid:
                            ids.append(self._local_id(str(cid)))
                return sorted(set(ids), key=lambda v: int(v[1:]) if v.startswith("v") and v[1:].isdigit() else 0)
        except (json.JSONDecodeError, TypeError):
            pass
        return sorted(set(re.findall(r"\bv\d+\b", out)), key=lambda v: int(v[1:]))

    def create(self, game_id: str, label: str, state: dict) -> str:
        cid = self.local.create(game_id, label, state)
        with telemetry.span("gen_ai.execute_tool", "sprite.checkpoint_create", {"game_id": game_id, "label": label, "gen_ai.tool.name": "sprite.checkpoint_create"}):
            before = set(self.sprite_list())
            out = self.runner(["checkpoints", "create"])
            sid = self._parse_id(out)
            if sid is None or sid in before:
                new = [v for v in self.sprite_list() if v not in before]
                if len(new) == 1:
                    sid = new[0]
            if sid is None:
                raise SpriteCheckpointError(f"could not read the new Sprite checkpoint id from: {out.strip()!r}")
        self._index[f"{game_id}/{cid}"] = sid
        self._save_index()
        telemetry.breadcrumb("sprite", f"checkpoint {sid} created", {"game_id": game_id, "checkpoint": cid})
        return cid

    def restore(self, game_id: str, cid: str) -> dict:
        sid = self._index.get(f"{game_id}/{cid}")
        if sid is None and self.index_path.exists():
            try:
                sid = json.loads(self.index_path.read_text()).get(f"{game_id}/{cid}")
            except json.JSONDecodeError:
                sid = None
        if sid is None:
            raise SpriteCheckpointError(f"no Sprite checkpoint recorded for {game_id}/{cid}")
        telemetry.breadcrumb("sprite.rewind", f"restoring Sprite checkpoint {sid}", {"game_id": game_id, "checkpoint": cid})
        with telemetry.span("gen_ai.execute_tool", "sprite.checkpoint_restore", {"game_id": game_id, "sprite_checkpoint": sid, "gen_ai.tool.name": "sprite.checkpoint_restore"}):
            self.runner(["checkpoints", "restore", sid])
        # The snapshot file was written before the Sprite checkpoint, so it is back on disk.
        return self.local.restore(game_id, cid)

    def list(self, game_id: str) -> list[str]:
        return self.local.list(game_id)


class SentryTraceLog(TraceLog):
    backend = "local-jsonl+sentry"
    sentry = True


def make_box(data_dir: Path):
    url = os.environ.get("BOX_GATEWAY_URL", "").strip()
    if url:
        return BoxGatewayScorebook(url, Path(data_dir) / "box")
    return BoxScorebook(Path(data_dir) / "box")


def make_checkpoints(data_dir: Path):
    if os.environ.get("DUDO_CHECKPOINT_BACKEND", "").strip().lower() == "sprite":
        return SpriteCheckpointStore(Path(data_dir) / "checkpoints")
    return CheckpointStore(Path(data_dir) / "checkpoints")


def make_traces(data_dir: Path):
    if telemetry.sentry_enabled():
        return SentryTraceLog(Path(data_dir) / "traces")
    return TraceLog(Path(data_dir) / "traces")
