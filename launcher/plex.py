"""plex.tv sign-in, the account's servers, search across them, and an item's versions.

Every server the account can reach is used: owned ones and ones shared with it. A server's
address is chosen by asking each advertised connection for `/identity` (unauthenticated, so no
token goes to an address that has not proven it is that machine) and keeping the best one that
answers as the right `machineIdentifier`: local before remote, relay last.
"""
from __future__ import annotations

import ipaddress
import json
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from dataclasses import dataclass, field

from .config import Config
from .state import State

VERSION = "1.0.0"
SSL_CTX = ssl.create_default_context()
SERVER_TTL_S = 600


class PlexError(Exception):
    def __init__(self, message: str, status: int | None = None, detail: str | None = None):
        super().__init__(message)
        self.status = status
        # The failure without the host in front of it ("timed out", "HTTP 401", a TLS error).
        self.detail = detail or message


def request(url: str, headers: dict[str, str], *, method: str = "GET", body: bytes | None = None,
            timeout: float = 10.0) -> tuple[bytes, str]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
            return r.read(), r.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        raise PlexError(f"HTTP {e.code} from {urllib.parse.urlsplit(url).netloc}", e.code,
                        f"HTTP {e.code}") from None
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        reason = getattr(e, "reason", e)
        if isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason):
            reason = "timed out"
        raise PlexError(f"{urllib.parse.urlsplit(url).netloc}: {reason}", detail=str(reason)) from None


def request_json(url: str, headers: dict[str, str], **kw):
    raw, _ = request(url, {**headers, "Accept": "application/json"}, **kw)
    try:
        return json.loads(raw or b"null")
    except ValueError:
        raise PlexError("the answer was not JSON") from None


@dataclass
class Connection:
    uri: str
    local: bool
    relay: bool
    ipv6: bool = False
    address: str = ""

    def rank(self) -> tuple:
        https = self.uri.startswith("https://")
        return (self.relay, not self.local, not https, self.ipv6)

    @property
    def kind(self) -> str:
        return "relay" if self.relay else "local" if self.local else "remote"


@dataclass
class Server:
    name: str
    machine_id: str
    token: str
    owned: bool
    connections: list[Connection]
    base_url: str | None = None
    error: str | None = None
    # plex.tv's own view: whether the server is signed in to it right now.
    presence: bool | None = None
    advertised: set[str] = field(default_factory=set)
    attempts: list[Attempt] = field(default_factory=list)
    # Addresses PLEX_IGNORE_NETWORKS kept from being tried at all.
    ignored: list[Connection] = field(default_factory=list)

    def public(self) -> dict:
        return {
            "name": self.name, "machineId": self.machine_id, "owned": self.owned,
            "reachable": self.base_url is not None, "error": self.error,
            "via": None if not self.base_url else (
                "relay" if any(c.relay and c.uri == self.base_url for c in self.connections)
                else urllib.parse.urlsplit(self.base_url).scheme),
            "address": self.base_url,
            "plexTvSaysOnline": self.presence,
            "attempts": [a.public() for a in self.attempts],
        }

    def summarize(self) -> None:
        """Set `error` from the attempts, in words that say what was tried."""
        if self.base_url:
            self.error = None
            return
        ignored = (f" ({len(self.ignored)} more ignored by PLEX_IGNORE_NETWORKS)"
                   if self.ignored else "")
        if not self.connections:
            self.error = ("no addresses to try" + ignored if self.ignored else
                          "plex.tv lists no addresses for this server"
                          + (" and reports it offline" if self.presence is False else ""))
            return
        tried = [a for a in self.attempts if a.result != "ignored"]
        counts: dict[str, int] = {}
        for a in tried:
            key = "answered as another machine" if a.result == "wrong-server" else a.detail
            counts[key] = counts.get(key, 0) + 1
        why = "; ".join(f"{n}× {k}" for k, n in sorted(counts.items(), key=lambda kv: -kv[1]))
        self.error = (f"none of {len(tried)} addresses answered as this server ({why}){ignored}"
                      + (" — plex.tv also reports it offline" if self.presence is False else ""))

    def get(self, path: str, params: dict | None = None, timeout: float = 10.0):
        if not self.base_url:
            raise PlexError(f"{self.name} is not reachable")
        q = ("?" + urllib.parse.urlencode(params)) if params else ""
        return request_json(self.base_url + path + q, {"X-Plex-Token": self.token}, timeout=timeout)


def _ignored(address: str, networks) -> bool:
    if not networks or not address:
        return False
    try:
        ip = ipaddress.ip_address(address.strip("[]"))
    except ValueError:
        return False
    return any(ip.version == n.version and ip in n for n in networks)


def connections_of(resource: dict, ignore_networks=()) -> tuple[list[Connection], list[Connection]]:
    """The connections worth trying, best first, and the ones `ignore_networks` rules out."""
    out: list[Connection] = []
    for c in resource.get("connections") or []:
        uri = (c.get("uri") or "").rstrip("/")
        if not uri.startswith(("http://", "https://")):
            continue
        local, relay, v6 = bool(c.get("local")), bool(c.get("relay")), bool(c.get("IPv6"))
        addr, port = c.get("address") or "", c.get("port")
        out.append(Connection(uri, local, relay, v6, addr))
        # A router that blocks DNS answers for *.plex.direct stops the https name from resolving
        # on the LAN; the plain address is the fallback (refused when the server requires TLS).
        if local and not relay and uri.startswith("https://") and addr and port and not v6:
            out.append(Connection(f"http://{addr}:{port}", True, False, False, addr))
    seen, keep, drop = set(), [], []
    for c in sorted(out, key=Connection.rank):
        if c.uri in seen:
            continue
        seen.add(c.uri)
        # A relay's address is Plex's relay, never one of the server's own networks.
        (drop if not c.relay and _ignored(c.address, ignore_networks) else keep).append(c)
    return keep, drop


@dataclass
class Attempt:
    """One address tried for a server, and what came back."""
    uri: str
    kind: str        # "local", "remote" or "relay"
    result: str      # "ok", "wrong-server", "failed", "not-needed" or "ignored"
    detail: str
    ms: int
    added: bool = False  # the plain-address fallback the launcher made up, not one plex.tv listed

    def public(self) -> dict:
        return {"uri": self.uri, "kind": self.kind, "result": self.result, "detail": self.detail,
                "ms": self.ms, "fallback": self.added}


def probe_identity(c: Connection, machine_id: str, timeout: float = 4.0,
                   advertised: set[str] | None = None) -> Attempt:
    added = advertised is not None and c.uri not in advertised
    started = time.monotonic()
    try:
        body = request_json(c.uri + "/identity", {}, timeout=timeout)
        got = ((body or {}).get("MediaContainer") or {}).get("machineIdentifier")
        ms = int((time.monotonic() - started) * 1000)
        if got == machine_id:
            return Attempt(c.uri, c.kind, "ok", "answered as this server", ms, added)
        return Attempt(c.uri, c.kind, "wrong-server",
                       f"answered as another machine ({got or 'no machineIdentifier'})", ms, added)
    except PlexError as e:
        return Attempt(c.uri, c.kind, "failed", e.detail, int((time.monotonic() - started) * 1000), added)


# Once an address answers, how long a pending address that could outrank it still gets.
RACE_GRACE_S = 0.5


def pick_connection(server: Server, timeout: float = 5.0, advertised: set[str] | None = None,
                    grace: float = RACE_GRACE_S) -> tuple[str | None, list[Attempt]]:
    """The best-ranked connection that answers as this machine, and every attempt made.

    Every address is tried at once. The race ends as soon as nothing still pending could beat the
    best answer (local before remote, https before http, relay last), or `grace` after the first
    answer: a dead address (a Docker bridge the server advertises, say) costs nothing then."""
    def added(c):
        return advertised is not None and c.uri not in advertised

    ignored = [Attempt(c.uri, c.kind, "ignored", "ignored by PLEX_IGNORE_NETWORKS", 0, added(c))
               for c in server.ignored]
    if not server.connections:
        return None, ignored
    pool = ThreadPoolExecutor(max_workers=min(32, len(server.connections)))
    futs = {pool.submit(probe_identity, c, server.machine_id, timeout - 1, advertised): c
            for c in server.connections}
    pending, best = set(futs), None
    deadline, grace_end = time.monotonic() + timeout, None
    while pending:
        end = deadline if grace_end is None else min(deadline, grace_end)
        left = end - time.monotonic()
        if left <= 0:
            break
        done, pending = wait(pending, timeout=left, return_when=FIRST_COMPLETED)
        for f in done:
            if f.result().result == "ok":
                c = futs[f]
                if best is None or c.rank() < best.rank():
                    best = c
                if grace_end is None:
                    grace_end = time.monotonic() + grace
        if best is not None and all(futs[f].rank() >= best.rank() for f in pending):
            break
    # Probes still running finish on their own (each has its own timeout); nothing waits for them.
    pool.shutdown(wait=False, cancel_futures=True)
    attempts = []
    for f, c in futs.items():
        if f in pending or not f.done() or f.cancelled():
            attempts.append(Attempt(c.uri, c.kind, "not-needed",
                                    "not waited for: a better address had answered", 0, added(c)))
        else:
            attempts.append(f.result())
    return (best.uri if best else None), attempts + ignored


class Plex:
    """The signed-in account and its servers."""

    def __init__(self, cfg: Config, state: State):
        self.cfg = cfg
        self.state = state
        self._lock = threading.Lock()
        self._servers: list[Server] = []
        self._fetched = 0.0
        if cfg.plex_token and not state.get("token"):
            state.update(token=cfg.plex_token)

    # ------------------------------------------------------------------ identity ---
    def headers(self, token: bool = True) -> dict[str, str]:
        h = {
            "X-Plex-Product": self.cfg.product,
            "X-Plex-Version": VERSION,
            "X-Plex-Client-Identifier": self.state.get("client_id"),
            "X-Plex-Platform": "Web",
            "X-Plex-Device-Name": self.cfg.product,
        }
        if token and self.token:
            h["X-Plex-Token"] = self.token
        return h

    @property
    def token(self) -> str | None:
        return self.state.get("token")

    def start_pin(self) -> dict:
        pin = request_json(f"{self.cfg.plex_tv_url}/api/v2/pins?strong=true", self.headers(False),
                           method="POST", body=b"")
        auth = "https://app.plex.tv/auth#?" + urllib.parse.urlencode({
            "clientID": self.state.get("client_id"),
            "code": pin["code"],
            "context[device][product]": self.cfg.product,
        })
        return {"id": pin["id"], "code": pin["code"], "authUrl": auth}

    def check_pin(self, pin_id: int) -> bool:
        pin = request_json(f"{self.cfg.plex_tv_url}/api/v2/pins/{int(pin_id)}", self.headers(False))
        token = (pin or {}).get("authToken")
        if not token:
            return False
        self.state.update(token=token)
        self.whoami(refresh=True)
        self.invalidate()
        return True

    def whoami(self, refresh: bool = False) -> str | None:
        if not self.token:
            return None
        if refresh or not self.state.get("user"):
            try:
                me = request_json(f"{self.cfg.plex_tv_url}/api/v2/user", self.headers())
                self.state.update(user=me.get("title") or me.get("username") or "Plex user")
            except PlexError as e:
                if e.status == 401:
                    self.sign_out()
                    return None
                raise
        return self.state.get("user")

    def sign_out(self) -> None:
        self.state.update(token=None, user=None)
        self.invalidate()

    # ------------------------------------------------------------------- servers ---
    def invalidate(self) -> None:
        with self._lock:
            self._servers, self._fetched = [], 0.0

    def servers(self, refresh: bool = False) -> list[Server]:
        with self._lock:
            if not refresh and self._servers and time.monotonic() - self._fetched < SERVER_TTL_S:
                return list(self._servers)
        if not self.token:
            raise PlexError("not signed in to Plex", 401)
        resources = request_json(
            f"{self.cfg.plex_tv_url}/api/v2/resources?includeHttps=1&includeRelay=1&includeIPv6=1",
            self.headers())
        servers = []
        for r in resources or []:
            if "server" not in (r.get("provides") or "").split(",") or not r.get("clientIdentifier"):
                continue
            keep, ignored = connections_of(r, self.cfg.ignore_networks)
            servers.append(Server(
                name=r.get("name") or "Plex server", machine_id=r["clientIdentifier"],
                token=r.get("accessToken") or self.token, owned=bool(r.get("owned")),
                connections=keep, ignored=ignored,
                presence=r.get("presence") if isinstance(r.get("presence"), bool) else None,
                advertised={(c.get("uri") or "").rstrip("/") for c in r.get("connections") or []}))
        with ThreadPoolExecutor(max_workers=max(1, min(8, len(servers)))) as pool:
            results = pool.map(lambda s: pick_connection(s, advertised=s.advertised), servers)
            for s, (uri, attempts) in zip(servers, results):
                s.base_url, s.attempts = uri, attempts
                s.summarize()
                log_server(s)
        servers.sort(key=lambda s: (not s.owned, s.name.lower()))
        with self._lock:
            self._servers, self._fetched = servers, time.monotonic()
        return list(servers)

    def server(self, machine_id: str) -> Server:
        for s in self.servers():
            if s.machine_id == machine_id:
                return s
        raise PlexError("unknown server", 404)

    # -------------------------------------------------------------------- search ---
    def search(self, query: str) -> dict:
        servers = self.servers()
        rows: list[dict] = []
        results, errors = self._each_server(lambda srv: search_server(srv, query), servers)
        for r in results:
            rows.extend(r)
        return {
            "groups": group_rows(rows, [s.machine_id for s in servers]),
            "errors": errors + [f"{s.name}: {s.error}" for s in servers if not s.base_url],
        }

    def _each_server(self, work, servers=None) -> tuple[list, list[str]]:
        """`work(server)` on every reachable server at once -> (results, errors)."""
        servers = self.servers() if servers is None else servers
        reachable = [s for s in servers if s.base_url]
        out, errors = [], []
        with ThreadPoolExecutor(max_workers=max(1, min(8, len(reachable)))) as pool:
            futs = {pool.submit(work, s): s for s in reachable}
            for f in as_completed(futs):
                try:
                    out.append(f.result())
                except PlexError as e:
                    errors.append(f"{futs[f].name}: {e}")
        return out, errors

    def continue_watching(self) -> dict:
        """Every server's Continue Watching, one row per title (a film in progress on two servers
        is one row), most recently watched first."""
        servers = self.servers()
        results, errors = self._each_server(continue_watching_server, servers)
        rows = [r for rs in results for r in rs]
        groups = group_rows(rows, [s.machine_id for s in servers], recent_first=True)
        groups.sort(key=lambda g: -(g.get("lastViewedAt") or 0))
        return {"groups": groups[:CONTINUE_MAX_ROWS], "errors": errors}

    def episodes(self, items: list[dict]) -> dict:
        """A show's episodes from every server that has it, merged by season and episode number,
        each listing the copies that can be launched, plus the episode to watch next."""
        def one(item):
            server = self.server(item["server"])
            try:
                body = server.get(f"/library/metadata/{rating_key(item['ratingKey'])}/allLeaves")
                return server, item, (body or {}).get("MediaContainer") or {}, None
            except PlexError as e:
                return server, item, None, str(e)
        with ThreadPoolExecutor(max_workers=max(1, min(8, len(items)))) as pool:
            results = list(pool.map(one, items))
        return merge_episodes(results)

    def options(self, items: list[dict]) -> list[dict]:
        """Every way to play one title, ONE entry per server: the versions of every copy of it on
        that server (a film can sit in two libraries, "Movies" and "4K Movies", as two items),
        best first. Each version keeps the item it belongs to, since that is what a launch names."""
        def one(item):
            server = self.server(item["server"])
            try:
                body = server.get(f"/library/metadata/{rating_key(item['ratingKey'])}")
                meta = ((body or {}).get("MediaContainer") or {}).get("Metadata") or []
                if not meta:
                    raise PlexError("the server no longer has this item")
                return server, item, meta[0], None
            except PlexError as e:
                return server, item, None, str(e)
        with ThreadPoolExecutor(max_workers=max(1, min(8, len(items)))) as pool:
            results = list(pool.map(one, items))
        return merge_by_server(results)

    def thumb(self, machine_id: str, path: str, wide: bool = False) -> tuple[bytes, str]:
        if not path.startswith("/library/"):
            raise PlexError("not a library image", 400)
        server = self.server(machine_id)
        if not server.base_url:
            raise PlexError("server not reachable", 502)
        w, h = (320, 180) if wide else (240, 360)  # an episode still, or a poster
        q = urllib.parse.urlencode({"width": w, "height": h, "minSize": 1, "upscale": 1,
                                    "url": path})
        return request(f"{server.base_url}/photo/:/transcode?{q}",
                       {"X-Plex-Token": server.token, "Accept": "image/*"}, timeout=10)


def log_server(s: Server) -> None:
    """Every address tried, in `docker compose logs`. Tokens are never part of an address."""
    state = f"via {s.base_url}" if s.base_url else f"UNREACHABLE: {s.error}"
    lines = [f"server '{s.name}' ({s.machine_id[:8]}…): {state}"]
    for a in s.attempts:
        mark = "ok " if a.result == "ok" else "-- "
        extra = " [plain-address fallback]" if a.added else ""
        lines.append(f"    {mark}{a.kind:<6} {a.uri}{extra}: {a.detail} ({a.ms} ms)")
    print("\n".join(lines), flush=True)


def rating_key(value) -> str:
    s = str(value).strip()
    if not s.isdigit() or len(s) > 20:
        raise PlexError("bad ratingKey", 400)
    return s


CONTINUE_MAX_ROWS = 40
SEARCHED_TYPES = ("movie", "show")


def _row(server: Server, m: dict, **extra) -> dict:
    """One item as the grouping and the page need it."""
    row = {
        "server": server.machine_id, "serverName": server.name, "owned": server.owned,
        "ratingKey": str(m["ratingKey"]), "type": m.get("type") or "", "title": m.get("title") or "",
        "year": m.get("year"), "guid": m.get("guid") or "",
        "guids": [g.get("id") for g in m.get("Guid") or [] if g.get("id")],
        "thumb": m.get("thumb") or "", "library": m.get("librarySectionTitle") or "",
        "edition": m.get("editionTitle") or "", "subtitle": "",
    }
    row.update(extra)
    return row


def search_server(server: Server, query: str) -> list[dict]:
    body = server.get("/hubs/search", {"query": query, "limit": 20, "includeGuids": 1})
    rows = []
    for hub in ((body or {}).get("MediaContainer") or {}).get("Hub") or []:
        if hub.get("type") not in SEARCHED_TYPES:
            continue
        for m in hub.get("Metadata") or []:
            if m.get("type") not in SEARCHED_TYPES or not m.get("ratingKey"):
                continue
            extra = {}
            if m["type"] == "show":
                n = int(m.get("leafCount") or 0)
                extra["subtitle"] = f"{n} episode{'' if n == 1 else 's'}" if n else "TV show"
            rows.append(_row(server, m, **extra))
    return rows


def episode_label(m: dict) -> str:
    """`S2 · E5 · Title`, leaving out what the server does not know."""
    parts = []
    if m.get("parentIndex") is not None:
        parts.append(f"S{m['parentIndex']}")
    if m.get("index") is not None:
        parts.append(f"E{m['index']}")
    if m.get("title"):
        parts.append(m["title"])
    return " · ".join(parts)


def continue_watching_server(server: Server) -> list[dict]:
    """The server's Continue Watching listing (the dedicated hub's own items, newest first)."""
    body = server.get("/hubs/continueWatching/items", {
        "X-Plex-Container-Start": 0, "X-Plex-Container-Size": 24, "includeGuids": 1})
    rows = []
    for m in ((body or {}).get("MediaContainer") or {}).get("Metadata") or []:
        if m.get("type") not in ("movie", "episode") or not m.get("ratingKey"):
            continue
        common = {"lastViewedAt": int(m.get("lastViewedAt") or 0),
                  "viewOffsetMs": int(m.get("viewOffset") or 0), "durationMs": int(m.get("duration") or 0)}
        if m["type"] == "episode":
            rows.append(_row(server, m, title=m.get("grandparentTitle") or m.get("title") or "",
                             subtitle=episode_label(m), year=None,
                             thumb=m.get("grandparentThumb") or m.get("parentThumb") or m.get("thumb") or "",
                             show=str(m.get("grandparentRatingKey") or ""), **common))
        else:
            rows.append(_row(server, m, **common))
    return rows


def group_rows(rows: list[dict], server_order: list[str], recent_first: bool = False) -> list[dict]:
    """One group per title: rows that share the Plex guid or an external id (IMDb, TMDB) are the
    same film, show or episode on different servers. A row with neither falls back to its title
    and year. The group shows its first member: by server order, or the most recently watched."""
    parent = list(range(len(rows)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    owner: dict[str, int] = {}
    for i, r in enumerate(rows):
        kind = r.get("type") or "movie"
        keys = [f"{kind}:{k}" for k in [r["guid"] if r["guid"].startswith("plex://") else "", *r["guids"]] if k]
        if not keys:
            keys = [f"{kind}:title:{r['title'].strip().lower()}|{r.get('subtitle', '').lower()}|{r['year']}"]
        if r["edition"]:
            # An edition (Director's Cut) is its own item in Plex: keep it a separate choice.
            keys = [f"{k}#{r['edition'].lower()}" for k in keys]
        for k in keys:
            if k in owner:
                parent[find(i)] = find(owner[k])
            else:
                owner[k] = i
    groups: dict[int, list[dict]] = {}
    for i, r in enumerate(rows):
        groups.setdefault(find(i), []).append(r)
    order = {m: n for n, m in enumerate(server_order)}
    out = []
    for members in groups.values():
        if recent_first:
            members.sort(key=lambda r: (-(r.get("lastViewedAt") or 0), order.get(r["server"], 99)))
        else:
            members.sort(key=lambda r: order.get(r["server"], 99))
        first = members[0]
        group = {
            "type": first.get("type") or "movie", "title": first["title"], "year": first["year"],
            "edition": first["edition"], "subtitle": first.get("subtitle") or "",
            "thumb": {"server": first["server"], "path": first["thumb"]} if first["thumb"] else None,
            "items": [{"server": r["server"], "serverName": r["serverName"], "owned": r["owned"],
                       "ratingKey": r["ratingKey"], "library": r["library"],
                       **({"show": r["show"]} if r.get("show") else {})} for r in members],
        }
        for k in ("lastViewedAt", "viewOffsetMs", "durationMs"):
            if k in first:
                group[k] = first[k]
        out.append(group)
    return out


def merge_episodes(results: list[tuple]) -> dict:
    """(server, show item, allLeaves container or None, error or None) per server -> seasons of
    episodes. Copies of one episode on several servers share a season and episode number; an
    episode without numbers keeps a row of its own. Watched and resume state come from the copy
    watched most recently."""
    episodes: dict[tuple, dict] = {}
    errors: list[str] = []
    for server, item, container, error in results:
        if error:
            errors.append(f"{server.name}: {error}")
            continue
        for m in container.get("Metadata") or []:
            if m.get("type") != "episode" or not m.get("ratingKey"):
                continue
            season, number = m.get("parentIndex"), m.get("index")
            key = (season, number) if season is not None and number is not None else \
                ("x", m.get("title") or "", m.get("originallyAvailableAt") or "", str(m["ratingKey"]))
            e = episodes.setdefault(key, {
                "season": season, "seasonTitle": m.get("parentTitle") or (f"Season {season}" if season is not None else "Other"),
                "index": number, "title": m.get("title") or "", "durationMs": int(m.get("duration") or 0),
                "aired": m.get("originallyAvailableAt") or "",
                "thumb": {"server": server.machine_id, "path": m["thumb"]} if str(m.get("thumb") or "").startswith("/library/") else None,
                "watched": False, "viewOffsetMs": 0, "lastViewedAt": 0, "items": [],
            })
            last = int(m.get("lastViewedAt") or 0)
            if last >= e["lastViewedAt"]:
                e["lastViewedAt"] = last
                e["watched"] = int(m.get("viewCount") or 0) > 0
                e["viewOffsetMs"] = int(m.get("viewOffset") or 0)
            e["items"].append({"server": server.machine_id, "serverName": server.name, "owned": server.owned,
                               "ratingKey": str(m["ratingKey"]),
                               "library": item.get("library") or container.get("librarySectionTitle") or ""})
    ordered = sorted(episodes.values(), key=lambda e: (
        e["season"] is None, e["season"] == 0, e["season"] or 0, e["index"] is None, e["index"] or 0, e["aired"]))
    seasons: dict = {}
    for e in ordered:
        seasons.setdefault(e["season"], {"season": e["season"], "title": e["seasonTitle"], "episodes": []})["episodes"].append(e)
    for e in ordered:
        e["nextUp"] = False
    nxt = next_up(ordered)
    if nxt is not None:
        ordered[nxt]["nextUp"] = True
    return {"seasons": list(seasons.values()), "errors": errors}


def next_up(ordered: list[dict]) -> int | None:
    """The index (in `ordered`) of the episode to watch next: the one in progress that was watched
    last, else the first unwatched one after the episode watched last, else the first unwatched."""
    if not ordered:
        return None
    started = [i for i, e in enumerate(ordered) if e["viewOffsetMs"] and not e["watched"]]
    if started:
        return max(started, key=lambda i: ordered[i]["lastViewedAt"])
    seen = [i for i, e in enumerate(ordered) if e["lastViewedAt"]]
    after = max(seen, key=lambda i: ordered[i]["lastViewedAt"]) + 1 if seen else 0
    for i in list(range(after, len(ordered))) + list(range(0, after)):
        if not ordered[i]["watched"]:
            return i
    return None


RESOLUTION = {"4k": "4K", "sd": "SD"}
CODECS = {"hevc": "HEVC", "h264": "H.264", "av1": "AV1", "mpeg2video": "MPEG-2", "vc1": "VC-1",
          "truehd": "TrueHD", "eac3": "E-AC-3", "ac3": "AC-3", "dca": "DTS", "dts": "DTS",
          "aac": "AAC", "flac": "FLAC", "opus": "Opus", "mp3": "MP3"}


def _video_stream(media: dict) -> dict:
    for part in media.get("Part") or []:
        for s in part.get("Stream") or []:
            if int(s.get("streamType") or 0) == 1:
                return s
    return {}


def describe(media: dict) -> dict:
    res = str(media.get("videoResolution") or "").lower()
    resolution = RESOLUTION.get(res) or (f"{res}p" if res.isdigit() else res.upper())
    video = _video_stream(media)
    trc = str(video.get("colorTrc") or "").lower()
    hdr = ("Dolby Vision" if video.get("DOVIPresent") in (True, 1, "1", "true")
           else "HDR10" if trc == "smpte2084" else "HLG" if trc == "arib-std-b67" else "")
    channels = int(media.get("audioChannels") or 0)
    layout = {1: "Mono", 2: "Stereo", 6: "5.1", 8: "7.1"}.get(channels, f"{channels}ch" if channels else "")
    acodec = CODECS.get(str(media.get("audioCodec") or "").lower(), str(media.get("audioCodec") or "").upper())
    size = sum(int(p.get("size") or 0) for p in media.get("Part") or [])
    kbps = int(media.get("bitrate") or 0)
    return {
        "id": int(media.get("id") or 0),
        "resolution": resolution,
        "hdr": hdr,
        "videoCodec": CODECS.get(str(media.get("videoCodec") or "").lower(), str(media.get("videoCodec") or "").upper()),
        "audio": " ".join(x for x in (acodec, layout) if x),
        "container": str(media.get("container") or "").upper(),
        "mbps": round(kbps / 1000, 1) if kbps else None,
        "sizeGb": round(size / 1e9, 1) if size else None,
    }


def versions_of(item: dict, meta: dict) -> list[dict]:
    """One row per version of one item, carrying what a launch of it needs."""
    media = meta.get("Media") or []
    rows = []
    for m in media:
        v = describe(m)
        v.update({
            "ratingKey": str(meta.get("ratingKey") or item["ratingKey"]),
            # Naming a version matters only where the item has more than one.
            "media": v["id"] if len(media) > 1 and v["id"] else None,
            "library": item.get("library") or meta.get("librarySectionTitle") or "",
            "viewOffsetMs": int(meta.get("viewOffset") or 0),
        })
        rows.append(v)
    return rows


def merge_by_server(results: list[tuple]) -> list[dict]:
    """(server, item, metadata or None, error or None) per item -> one entry per server, in the
    order the servers first appear, its versions best first (resolution, then bitrate)."""
    out: dict[str, dict] = {}
    for server, item, meta, error in results:
        entry = out.setdefault(server.machine_id, {
            "server": server.machine_id, "serverName": server.name, "owned": server.owned,
            "versions": [], "errors": [], "libraries": [],
        })
        lib = item.get("library") or (meta or {}).get("librarySectionTitle") or ""
        if lib and lib not in entry["libraries"]:
            entry["libraries"].append(lib)
        if error:
            entry["errors"].append(f"{lib or 'item ' + str(item.get('ratingKey'))}: {error}")
        else:
            entry["versions"].extend(versions_of(item, meta))
    for entry in out.values():
        entry["versions"].sort(key=lambda v: (-RES_ORDER.get(v["resolution"], 0), -(v["mbps"] or 0)))
        entry["error"] = "; ".join(entry["errors"]) if not entry["versions"] and entry["errors"] else None
    return list(out.values())


RES_ORDER = {"8K": 6, "4K": 5, "1440p": 4, "1080p": 3, "720p": 2, "576p": 1, "480p": 1}
