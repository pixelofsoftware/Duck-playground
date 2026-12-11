"""HTTP server of the Duckling Playground (Python standard library only).

    python3 -m playground.server --host 0.0.0.0 --port 8080

API (JSON):
    GET  /api/toolchains                     installed compiler versions + what each supports
    GET  /api/examples?version=0.3           example programs for that version
    POST /api/run      {version, files, stdin, mode, ir, opt}
    POST /api/compare  {versions, files, stdin}    same program on several compiler versions
    POST /api/share    {version, files, stdin, mode}  -> {id}
    GET  /api/share/<id>
    GET  /api/health
    POST /api/debug/start   {version, files, stdin, breakpoints: {file: [lines]}}  (Duckling 0.3+)
    POST /api/debug/action  {session, action: continue|pause|step_over|step_into|step_out|input|
                             breakpoints|stop, ...}
    POST /api/debug/state   {session, since, wait, frame, temps}   (long poll while running)
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import compiler, debugger, sandbox
from .shares import ShareStore
from .toolchains import ROOT, Registry, version_key

STATIC = os.path.join(ROOT, "static")
EXAMPLES = os.path.join(ROOT, "examples")
MAX_BODY = 512 * 1024


class RateLimiter:
    """Token bucket per client address."""

    def __init__(self, per_minute: int):
        self.rate = per_minute / 60.0
        self.capacity = max(1, per_minute)
        self.buckets: dict = {}
        self.lock = threading.Lock()

    def allow(self, key: str, cost: float = 1.0) -> bool:
        if self.rate <= 0:
            return True
        now = time.monotonic()
        with self.lock:
            tokens, last = self.buckets.get(key, (self.capacity, now))
            tokens = min(self.capacity, tokens + (now - last) * self.rate)
            if tokens < cost:
                self.buckets[key] = (tokens, now)
                return False
            self.buckets[key] = (tokens - cost, now)
            if len(self.buckets) > 10000:
                self.buckets.clear()
            return True


class App:
    def __init__(self, state_dir: str, work_dir: str, slots: int, rate_per_minute: int,
                 registry: Registry | None = None):
        os.makedirs(work_dir, exist_ok=True)
        os.chmod(work_dir, 0o755)
        self.registry = registry or Registry()
        self.work_dir = os.path.join(work_dir, "jobs")
        os.makedirs(self.work_dir, exist_ok=True)
        os.chmod(self.work_dir, 0o711)
        self.std_cache = compiler.StdCache(os.path.join(work_dir, "cache"))
        self.shares = ShareStore(os.path.join(state_dir, "shares.sqlite3"))
        self.gate = compiler.Gate(slots)
        self.limiter = RateLimiter(rate_per_minute)
        self.pool = ThreadPoolExecutor(max_workers=max(2, slots))
        self.debug = debugger.DebugManager(self.std_cache, self.work_dir,
                                           max_sessions=int(os.environ.get("DPG_DEBUG_SESSIONS", str(2 * slots))))

    def warm_up(self) -> None:
        """Compile the standard library of every installed version in the background."""
        def work():
            for t in self.registry.all():
                try:
                    self.std_cache.path(t)
                except Exception:
                    traceback.print_exc()
        threading.Thread(target=work, daemon=True).start()

    # ---- API ---------------------------------------------------------------------------------
    def toolchain(self, version):
        if version is not None and not isinstance(version, str):
            raise compiler.RequestError("'version' must be a string such as \"0.3\".")
        t = self.registry.get(version)
        if t is None:
            installed = ", ".join(x.version for x in self.registry.all()) or "none"
            raise compiler.RequestError(f"Duckling {version} is not installed here (installed: {installed}).")
        return t

    def run(self, body: dict) -> dict:
        t = self.toolchain(body.get("version"))
        with self.gate:
            return compiler.execute(t, body.get("files") or [], stdin=body.get("stdin") or "",
                                    mode=body.get("mode") or "run", ir=body.get("ir"),
                                    opt=str(body.get("opt") or "0"), std_cache=self.std_cache,
                                    workdir_base=self.work_dir)

    def compare(self, body: dict) -> dict:
        versions = body.get("versions") or [t.version for t in self.registry.all()]
        if not isinstance(versions, list) or len(versions) > 12:
            raise compiler.RequestError("Pick at most 12 versions to compare.")
        files = body.get("files") or []

        def one(version):
            try:
                t = self.toolchain(version)
                return self.run({"version": version, "files": files, "stdin": body.get("stdin"),
                                 "mode": "run", "opt": body.get("opt") or "0"})
            except compiler.RequestError as exc:
                return {"version": version, "error": str(exc)}
        results = list(self.pool.map(one, versions))
        return {"results": results}

    def examples(self, version) -> dict:
        t = self.toolchain(version)
        folders = sorted((d for d in os.listdir(EXAMPLES) if os.path.isdir(os.path.join(EXAMPLES, d))),
                         key=version_key, reverse=True)
        # Exact version first; a brand-new release falls back to the newest examples of an older
        # version that uses the same driver (same file layout), then to any older ones.
        chosen = None
        if t.version in folders:
            chosen = t.version
        else:
            older = [d for d in folders if version_key(d) <= version_key(t.version)] or folders
            for d in older:
                meta = self.registry.get(d)
                if meta is not None and meta.driver.name == t.driver.name:
                    chosen = d
                    break
            chosen = chosen or (older[0] if older else None)
        if chosen is None:
            return {"version": t.version, "from": None, "examples": []}
        with open(os.path.join(EXAMPLES, chosen, "examples.json"), encoding="utf-8") as handle:
            index = json.load(handle)
        items = []
        for ex in index:
            files = []
            for name in ex["files"]:
                with open(os.path.join(EXAMPLES, chosen, ex["id"], name), encoding="utf-8") as handle:
                    files.append({"name": name, "content": handle.read()})
            items.append(dict(ex, files=files))
        return {"version": t.version, "from": chosen, "examples": items}

    # ---- debugger ----------------------------------------------------------------------------
    def debug_start(self, body: dict, client: str) -> dict:
        t = self.toolchain(body.get("version"))
        with self.gate:
            return self.debug.start(t, body.get("files") or [], body.get("stdin") or "",
                                    body.get("breakpoints"), client)

    @staticmethod
    def _view(body: dict) -> tuple:
        frame = body.get("frame") if isinstance(body.get("frame"), int) else 0
        return max(0, frame), bool(body.get("temps"))

    def debug_action(self, body: dict) -> dict:
        action = body.get("action")
        if action == "stop":
            sid = body.get("session")
            if isinstance(sid, str):
                self.debug.stop(sid)
            return {"state": "exited", "message": "Debugging stopped.", "session": sid}
        session = self.debug.get(body.get("session"))
        if not isinstance(action, str):
            raise debugger.DebugError("Missing 'action'.")
        session.action(action, body)
        if action in ("continue", "pause", "input", "next", "step_over", "step_into", "step_out"):
            end = time.monotonic() + 2.0
            session.wait_settled(2.0)
            while session.stepping and time.monotonic() < end:
                time.sleep(0.02)
        return session.snapshot(*self._view(body))

    def debug_state(self, body: dict) -> dict:
        session = self.debug.get(body.get("session"))
        since = body.get("since")
        wait = body.get("wait") if isinstance(body.get("wait"), (int, float)) else 0
        if isinstance(since, int) and wait > 0:
            session.wait_change(since, min(float(wait), 10.0))
        return session.snapshot(*self._view(body))

    def share(self, body: dict) -> dict:
        files = body.get("files") or []
        t = self.toolchain(body.get("version"))
        compiler.validate(files, body.get("stdin") or "", body.get("mode") or "run", t, body.get("ir"))
        payload = {"version": t.version, "files": [{"name": f["name"], "content": f["content"]} for f in files],
                   "stdin": str(body.get("stdin") or ""), "mode": body.get("mode") or "run",
                   "ir": body.get("ir") if isinstance(body.get("ir"), str) else None, "opt": str(body.get("opt") or "0")}
        return {"id": self.shares.save(payload)}


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "DucklingPlayground"

        def version_string(self):
            # The default adds "Python/3.x.y"; don't tell clients which Python version runs here.
            return self.server_version

        def log_message(self, fmt, *args):
            sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

        def client(self) -> str:
            forwarded = self.headers.get("X-Forwarded-For") if os.environ.get("DPG_TRUST_PROXY") else None
            return (forwarded.split(",")[0].strip() if forwarded else self.client_address[0])

        def send_json(self, data, status=HTTPStatus.OK):
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def send_static(self, path):
            full = os.path.realpath(os.path.join(STATIC, path))
            if not full.startswith(os.path.realpath(STATIC) + os.sep) or not os.path.isfile(full):
                return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            with open(full, "rb") as handle:
                body = handle.read()
            self.send_response(HTTPStatus.OK)
            ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype.endswith("javascript"):
                ctype += "; charset=utf-8"
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:")
            self.end_headers()
            self.wfile.write(body)

        def read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                raise compiler.RequestError("Request too large.")
            try:
                data = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                raise compiler.RequestError("Invalid JSON.")
            if not isinstance(data, dict):
                raise compiler.RequestError("Expected a JSON object.")
            return data

        def do_GET(self):
            url = urlparse(self.path)
            query = parse_qs(url.query)
            try:
                if url.path == "/api/toolchains":
                    data = app.registry.listing()
                    for item in data["toolchains"]:
                        t = app.registry.get(item["version"])
                        item["language"]["debug"] = bool(t and debugger.debuggable(t))
                    data["sandbox"] = sandbox.describe()
                    return self.send_json(data)
                if url.path == "/api/examples":
                    return self.send_json(app.examples((query.get("version") or [None])[0]))
                if url.path.startswith("/api/share/"):
                    item = app.shares.load(url.path.rsplit("/", 1)[-1])
                    if item is None:
                        return self.send_json({"error": "No such shared program."}, HTTPStatus.NOT_FOUND)
                    return self.send_json(item)
                if url.path == "/api/health":
                    return self.send_json({"ok": True, "toolchains": [t.version for t in app.registry.all()]})
                if url.path in ("/", "/index.html") or url.path.startswith("/s/"):
                    return self.send_static("index.html")
                if url.path.startswith("/static/"):
                    return self.send_static(url.path[len("/static/"):])
                return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            except compiler.RequestError as exc:
                return self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

        def do_POST(self):
            url = urlparse(self.path)
            client = self.client()
            routes = {"/api/run": (app.run, 1), "/api/compare": (app.compare, 3), "/api/share": (app.share, 1),
                      "/api/debug/start": (lambda body: app.debug_start(body, client), 1),
                      "/api/debug/action": (app.debug_action, 0.1),
                      "/api/debug/state": (app.debug_state, 0.02)}
            if url.path not in routes:
                return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            action, cost = routes[url.path]
            if not app.limiter.allow(client, cost):
                return self.send_json({"error": "Too many requests, slow down a little."},
                                      HTTPStatus.TOO_MANY_REQUESTS)
            try:
                return self.send_json(action(self.read_json()))
            except (compiler.RequestError, ValueError) as exc:
                return self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except Exception:
                traceback.print_exc()
                return self.send_json({"error": "Internal error."}, HTTPStatus.INTERNAL_SERVER_ERROR)

    return Handler


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="Duckling Playground server")
    parser.add_argument("--host", default=os.environ.get("DPG_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("DPG_PORT", "8080")))
    parser.add_argument("--state-dir", default=os.environ.get("DPG_STATE_DIR", os.path.join(ROOT, "var")),
                        help="where share links are stored")
    parser.add_argument("--work-dir", default=os.environ.get("DPG_WORK_DIR", "/var/tmp/duckling-playground"),
                        help="build directories and the standard library cache")
    parser.add_argument("--slots", type=int, default=int(os.environ.get("DPG_SLOTS", str(os.cpu_count() or 2))),
                        help="compilations running at the same time")
    parser.add_argument("--rate", type=int, default=int(os.environ.get("DPG_RATE", "60")),
                        help="runs per minute per client (0 = unlimited)")
    args = parser.parse_args(argv)
    app = App(args.state_dir, args.work_dir, args.slots, args.rate)
    found = app.registry.all()
    if not found:
        print(f"warning: no toolchains in {app.registry.install_root}; run scripts/toolchains.py sync",
              file=sys.stderr)
    app.warm_up()
    server = ThreadingHTTPServer((args.host, args.port), make_handler(app))
    server.daemon_threads = True
    print(f"Duckling Playground on http://{args.host}:{args.port}  "
          f"(toolchains: {', '.join(t.version for t in found) or 'none'}; sandbox: {sandbox.describe()})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.debug.stop_all()


if __name__ == "__main__":
    main()
