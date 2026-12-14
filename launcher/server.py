"""The web app: a single page plus a small JSON API.

GET  /                      the page
GET  /api/status            signed in? TV configured and awake?
POST /api/auth/pin          start "Sign in with Plex"      GET /api/auth/pin/<id>  finished yet?
POST /api/auth/signout
GET  /api/servers[?refresh=1]
GET  /api/search?q=...      films grouped across servers
POST /api/options           {"items":[{"server","ratingKey"}]} -> each server's versions
GET  /api/continue           Continue Watching from every server, one row per title
POST /api/episodes          {"items":[{"server","ratingKey"}]} (a show) -> seasons of episodes
GET  /api/thumb?server=&path=[&wide=1]
POST /api/app               {"appId"}: which install the next launches open (kept across restarts)
POST /api/control           {"control": "ssh"|"lg"}: how the launcher reaches the TV (kept too)
POST /api/lg/pair           pair with LG's remote API (the TV asks on screen) -> {"job"}
POST /api/lg/forget         drop the stored pairing
POST /api/launch            {"server","ratingKey","media","action"} -> {"job"}
GET  /api/jobs/<id>
"""
from __future__ import annotations

import base64
import hmac
import itertools
import json
import os
import signal
import sys
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .config import Config
from .lgremote import LgRemote
from .plex import Plex, PlexError
from .state import State
from .tv import Controller, Tv, TvError, build_link

STATIC = os.path.join(os.path.dirname(__file__), "static")
MAX_BODY = 64 * 1024
MAX_JOBS = 20
CONTROLS = (("ssh", "SSH"), ("lg", "LG remote"))


class Jobs:
    """Launches run one at a time, off the request thread; the page polls their log."""

    def __init__(self):
        self._lock = threading.Lock()
        self._jobs: dict[str, dict] = {}
        self._ids = itertools.count(1)
        self._busy = threading.Lock()

    def start(self, title: str, work) -> str | None:
        if not self._busy.acquire(blocking=False):
            return None
        job_id = str(next(self._ids))
        job = {"id": job_id, "title": title, "state": "running", "log": [], "started": time.time()}
        with self._lock:
            self._jobs[job_id] = job
            for old in sorted(self._jobs, key=int)[:-MAX_JOBS]:
                del self._jobs[old]

        def log(line: str):
            with self._lock:
                job["log"].append({"t": round(time.time() - job["started"], 1), "msg": line})

        def run():
            try:
                work(log)
                state, err = "done", None
            except (TvError, PlexError) as e:
                state, err = "failed", str(e)
            except Exception as e:  # noqa: BLE001 - the page must hear about anything
                state, err = "failed", f"unexpected error: {e}"
            with self._lock:
                job["state"] = state
                if err:
                    job["log"].append({"t": round(time.time() - job["started"], 1), "msg": err})
            self._busy.release()

        threading.Thread(target=run, name=f"launch-{job_id}", daemon=True).start()
        return job_id

    def get(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return json.loads(json.dumps(job)) if job else None


class App:
    def __init__(self, cfg: Config, plex: Plex | None = None, tv: Tv | None = None,
                 lg: LgRemote | None = None):
        self.cfg = cfg
        self.state = State(cfg.data_dir)
        self.plex = plex or Plex(cfg, self.state)
        self.tv = tv or Tv(cfg)
        self.lg = lg or LgRemote(cfg, self.state)
        self.jobs = Jobs()

    @property
    def control(self) -> str:
        """How the launcher reaches the TV: SSH unless the page picked LG's remote API."""
        return "lg" if self.state.get("control") == "lg" else "ssh"

    @property
    def controller(self) -> Controller:
        return self.lg if self.control == "lg" else self.tv

    def choose_control(self, control) -> None:
        if control not in dict(CONTROLS):
            raise ValueError(f"{control!r} is not one of {', '.join(dict(CONTROLS))}")
        self.state.update(control=control)

    @property
    def app_id(self) -> str:
        """The page's choice of install, else APP_ID."""
        chosen = self.state.get("app_id")
        return chosen if chosen in dict(self.cfg.installs()) else self.cfg.app_id

    def choose_app(self, app_id) -> None:
        if app_id not in dict(self.cfg.installs()):
            raise ValueError(f"{app_id!r} is not one of the installs the launcher offers")
        self.state.update(app_id=app_id)

    def launch(self, body: dict) -> str | None:
        link = build_link(body.get("server"), body.get("ratingKey", ""), body.get("action", "play"),
                          body.get("media"))
        title = str(body.get("title") or f"item {link['ratingKey']}")[:200]
        # The install and the route chosen when Play was pressed, whatever the page does next.
        app_id, controller = self.app_id, self.controller
        return self.jobs.start(title, lambda log: controller.launch(link, log, app_id))


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "PlynLauncher"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # quieter than the default, and never logs a query
            pass

        # --------------------------------------------------------------- plumbing ---
        def _authorized(self) -> bool:
            if not app.cfg.password:
                return True
            header = self.headers.get("Authorization", "")
            if header.startswith("Basic "):
                try:
                    _, _, pw = base64.b64decode(header[6:]).decode().partition(":")
                    if hmac.compare_digest(pw.encode(), app.cfg.password.encode()):
                        return True
                except (ValueError, UnicodeDecodeError):
                    pass
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self.send_header("WWW-Authenticate", 'Basic realm="Plyn Launcher"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False

        def _send(self, status: int, body: bytes, ctype: str, cache: str = "no-store"):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, status: int = 200):
            self._send(status, json.dumps(obj).encode(), "application/json")

        def _error(self, status: int, message: str):
            self._json({"error": message}, status)

        def _body(self) -> dict:
            data = json.loads(self._raw or b"{}")
            if not isinstance(data, dict):
                raise ValueError("expected a JSON object")
            return data

        def _read_body(self) -> bool:
            """Take the whole request body off the connection, whether or not the route reads it:
            the browser keeps the connection alive, and unread bytes would prefix its next request."""
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if n < 0 or n > MAX_BODY:
                self.close_connection = True
                self._error(413, "request too large")
                return False
            self._raw = self.rfile.read(n) if n else b""
            return True

        def _dispatch(self, method: str):
            if not self._read_body():
                return
            if not self._authorized():
                return
            # A cross-site form cannot set this header, so a page elsewhere cannot launch things.
            if method == "POST" and self.headers.get("X-Requested-With") != "plyn-launcher":
                return self._error(403, "missing X-Requested-With")
            url = urllib.parse.urlsplit(self.path)
            q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
            try:
                self._route(method, url.path, q)
            except PlexError as e:
                self._error(e.status if e.status and 400 <= e.status < 600 else 502, str(e))
            except TvError as e:
                self._error(400, str(e))
            except (ValueError, KeyError, TypeError) as e:
                self._error(400, f"bad request: {e}")

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

        # ----------------------------------------------------------------- routes ---
        def _route(self, method: str, path: str, q: dict):
            if method == "GET" and path in ("/", "/index.html"):
                with open(os.path.join(STATIC, "index.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if method == "GET" and path == "/api/status":
                user = None
                plex_error = None
                try:
                    user = app.plex.whoami()
                except PlexError as e:
                    plex_error = str(e)
                problems = app.cfg.problems(app.control)
                return self._json({
                    "plex": {"signedIn": bool(app.plex.token), "user": user, "error": plex_error},
                    "tv": {"configured": not problems, "problems": problems,
                           "awake": app.controller.reachable() if app.cfg.tv_host else False,
                           "control": app.control,
                           "controls": [{"id": i, "label": n} for i, n in CONTROLS],
                           "lgPaired": app.lg.paired,
                           "canWake": bool(app.cfg.tv_mac), "appId": app.app_id,
                           "apps": [{"id": i, "label": n} for i, n in app.cfg.installs()],
                           "dryRun": app.cfg.dry_run},
                })
            if method == "POST" and path == "/api/auth/pin":
                return self._json(app.plex.start_pin())
            if method == "GET" and path.startswith("/api/auth/pin/"):
                return self._json({"done": app.plex.check_pin(int(path.rsplit("/", 1)[1]))})
            if method == "POST" and path == "/api/auth/signout":
                app.plex.sign_out()
                return self._json({"ok": True})
            if method == "GET" and path == "/api/servers":
                servers = app.plex.servers(refresh=q.get("refresh") == "1")
                return self._json({"servers": [s.public() for s in servers]})
            if method == "GET" and path == "/api/search":
                query = q.get("q", "").strip()
                if not query:
                    return self._json({"groups": [], "errors": []})
                return self._json(app.plex.search(query[:100]))
            if method == "POST" and path == "/api/options":
                items = self._body().get("items") or []
                if not isinstance(items, list) or not 0 < len(items) <= 20:
                    raise ValueError("items must list 1 to 20 entries")
                return self._json({"options": app.plex.options(items)})
            if method == "GET" and path == "/api/continue":
                return self._json(app.plex.continue_watching())
            if method == "POST" and path == "/api/episodes":
                items = self._body().get("items") or []
                if not isinstance(items, list) or not 0 < len(items) <= 20:
                    raise ValueError("items must list 1 to 20 entries")
                return self._json(app.plex.episodes(items))
            if method == "GET" and path == "/api/thumb":
                data, ctype = app.plex.thumb(q.get("server", ""), q.get("path", ""), q.get("wide") == "1")
                if not ctype.startswith("image/"):
                    return self._error(502, "not an image")
                return self._send(200, data, ctype, cache="private, max-age=86400")
            if method == "POST" and path == "/api/app":
                app.choose_app(self._body().get("appId"))
                return self._json({"appId": app.app_id})
            if method == "POST" and path == "/api/control":
                app.choose_control(self._body().get("control"))
                return self._json({"control": app.control})
            if method == "POST" and path == "/api/lg/pair":
                job = app.jobs.start("Pairing with the TV", app.lg.pair)
                if job is None:
                    return self._error(409, "a launch or pairing is already in progress")
                return self._json({"job": job})
            if method == "POST" and path == "/api/lg/forget":
                app.lg.forget()
                return self._json({"lgPaired": False})
            if method == "POST" and path == "/api/launch":
                job = app.launch(self._body())
                if job is None:
                    return self._error(409, "a launch is already in progress")
                return self._json({"job": job})
            if method == "GET" and path.startswith("/api/jobs/"):
                job = app.jobs.get(path.rsplit("/", 1)[1])
                return self._json(job) if job else self._error(404, "no such job")
            self._error(404, "not found")

    return Handler


def serve(cfg: Config) -> None:
    app = App(cfg)
    httpd = ThreadingHTTPServer((cfg.listen_host, cfg.listen_port), make_handler(app))
    httpd.daemon_threads = True
    print(f"Plyn Launcher on http://{cfg.listen_host}:{cfg.listen_port}"
          f"{' (dry run: TV commands are only logged)' if cfg.dry_run else ''}", flush=True)
    for p in cfg.problems(app.control):
        print(f"  config: {p}", flush=True)
    # As PID 1 in a container nothing stops on SIGTERM unless asked to: `docker stop` would wait
    # out its 10 s and kill.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
