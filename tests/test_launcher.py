"""Host tests for the launcher: a stub plex.tv and stub PMS servers on loopback, and a fake ssh.

LG's remote API is a stub WebSocket server built on the launcher's own frame code.

Run from the repository root:  python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from subprocess import CompletedProcess

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from launcher import plex as plexmod  # noqa: E402
from launcher.config import Config  # noqa: E402
from launcher.server import App, make_handler  # noqa: E402
from launcher.tv import Tv, TvError, build_link, close_script, launch_script, magic_packet  # noqa: E402
from launcher import ws  # noqa: E402
from launcher.lgremote import LgRemote, Refused  # noqa: E402
from launcher.state import State  # noqa: E402


class Stub:
    """An HTTP server on loopback answering `routes(method, path, headers) -> (status, obj)`."""

    def __init__(self, routes):
        self.seen: list[tuple[str, str, dict]] = []
        stub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _go(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    self.rfile.read(n)
                stub.seen.append((method, self.path, dict(self.headers)))
                status, obj = routes(method, self.path, self.headers)
                body = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "image/jpeg" if isinstance(obj, bytes) else "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self._go("GET")

            def do_POST(self):
                self._go("POST")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def movie(rk, title, year, guid, guids=(), edition="", library="Movies"):
    return {"ratingKey": rk, "type": "movie", "title": title, "year": year, "guid": guid,
            "Guid": [{"id": g} for g in guids], "thumb": f"/library/metadata/{rk}/thumb/1",
            "librarySectionTitle": library, **({"editionTitle": edition} if edition else {})}


def episode(rk, season, number, title, show_rk, **kw):
    return {"ratingKey": rk, "type": "episode", "parentIndex": season, "index": number, "title": title,
            "parentTitle": "Specials" if season == 0 else f"Season {season}", "grandparentTitle": "Series",
            "grandparentRatingKey": show_rk, "grandparentThumb": f"/library/metadata/{show_rk}/thumb/1",
            "thumb": f"/library/metadata/{rk}/thumb/1", "duration": 1_800_000, **kw}


SHOW_GUID = "plex://show/5d9c08"


def pms(machine, catalog, details, shows=(), leaves=None, continuing=(), extra_details=None):
    details = {**details, **(extra_details or {})}

    def routes(method, path, headers):
        if path == "/identity":
            return 200, {"MediaContainer": {"machineIdentifier": machine}}
        if headers.get("X-Plex-Token") != f"tok-{machine}":
            return 401, {}
        if path.startswith("/hubs/search"):
            return 200, {"MediaContainer": {"Hub": [
                {"type": "movie", "Metadata": catalog},
                {"type": "show", "Metadata": list(shows)},
                {"type": "actor", "Directory": [{"tag": "Someone"}]}]}}
        if path.startswith("/hubs/continueWatching/items"):
            return 200, {"MediaContainer": {"Metadata": list(continuing)}}
        if path.split("?")[0].endswith("/allLeaves"):
            rk = path.split("/")[3]
            if rk in (leaves or {}):
                return 200, {"MediaContainer": {"librarySectionTitle": "TV", "Metadata": leaves[rk]}}
            return 404, {}
        if path.startswith("/library/metadata/"):
            rk = path.split("/")[3].split("?")[0]
            if rk in details:
                return 200, {"MediaContainer": {"Metadata": [details[rk]]}}
            return 404, {}
        if path.startswith("/photo/:/transcode"):
            return 200, b"\xff\xd8jpeg"
        return 404, {}
    return Stub(routes)


FILM_GUID = "plex://movie/5d7768"


def dead_port() -> int:
    """A loopback port nothing listens on."""
    import socket
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        # Server A: two versions of the film. Server B: the same film by IMDb id only (a legacy
        # agent), and its Director's Cut edition. Server C: answers /identity as another machine.
        self.a = pms("aaa111", [movie("10", "Film", 2001, FILM_GUID, ["imdb://tt01"]),
                                movie("11", "Film", 2001, FILM_GUID, ["imdb://tt01"], library="4K Movies")], {
            "11": {"ratingKey": "11", "title": "Film", "year": 2001, "Media": [
                {"id": 503, "videoResolution": "4k", "videoCodec": "hevc", "bitrate": 80000, "Part": []}]},
            "10": {"ratingKey": "10", "title": "Film", "year": 2001, "duration": 7200000, "viewOffset": 600000,
                   "Media": [
                       {"id": 501, "videoResolution": "4k", "videoCodec": "hevc", "audioCodec": "truehd",
                        "audioChannels": 8, "container": "mkv", "bitrate": 58000,
                        "Part": [{"size": 62_000_000_000, "Stream": [
                            {"streamType": 1, "colorTrc": "smpte2084", "DOVIPresent": True}]}]},
                       {"id": 502, "videoResolution": "1080", "videoCodec": "h264", "audioCodec": "ac3",
                        "audioChannels": 6, "container": "mp4", "bitrate": 9000,
                        "Part": [{"size": 8_000_000_000, "Stream": [{"streamType": 1}]}]}]}},
            extra_details={"52": {"ratingKey": "52", "title": "Two", "type": "episode", "Media": [
                {"id": 601, "videoResolution": "1080", "videoCodec": "hevc", "bitrate": 8000, "Part": []},
                {"id": 602, "videoResolution": "720", "videoCodec": "h264", "bitrate": 3000, "Part": []}]}},
            shows=[{"ratingKey": "50", "type": "show", "title": "Series", "year": 2019, "guid": SHOW_GUID,
                    "leafCount": 3, "thumb": "/library/metadata/50/thumb/1", "librarySectionTitle": "TV"}],
            leaves={"50": [episode("51", 1, 1, "One", "50", viewCount=1, lastViewedAt=100),
                           episode("52", 1, 2, "Two", "50"),
                           episode("59", 0, 1, "Behind the scenes", "50")]},
            continuing=[{**movie("10", "Film", 2001, FILM_GUID, ["imdb://tt01"]), "viewOffset": 600000,
                         "duration": 7200000, "lastViewedAt": 50}])
        self.b = pms("bbb222", [movie("77", "Film", 2001, "com.plexapp.agents.imdb://tt01?lang=en", ["imdb://tt01"]),
                                movie("78", "Film", 2001, FILM_GUID, ["imdb://tt01"], edition="Director's Cut")], {
            "77": {"ratingKey": "77", "title": "Film", "year": 2001, "Media": [
                {"id": 900, "videoResolution": "720", "videoCodec": "h264", "bitrate": 4000, "Part": []}]}},
            extra_details={"82": {"ratingKey": "82", "title": "Two", "type": "episode", "viewOffset": 300000,
                                  "Media": [{"id": 900, "videoResolution": "4k", "videoCodec": "hevc", "bitrate": 20000, "Part": []}]}},
            shows=[{"ratingKey": "80", "type": "show", "title": "Series", "year": 2019, "guid": SHOW_GUID,
                    "leafCount": 3, "librarySectionTitle": "Shows"}],
            leaves={"80": [episode("81", 1, 1, "One", "80"),
                           episode("82", 1, 2, "Two", "80", viewOffset=300000, lastViewedAt=200),
                           episode("83", 2, 1, "Three", "80")]},
            continuing=[{**episode("82", 1, 2, "Two", "80", viewOffset=300000, lastViewedAt=200),
                         "guid": "plex://episode/e2"},
                        {**movie("77", "Film", 2001, "com.plexapp.agents.imdb://tt01?lang=en", ["imdb://tt01"]),
                         "viewOffset": 60000, "lastViewedAt": 40}])
        self.c = pms("zzz999", [], {})
        servers = [
            {"name": "Basement", "provides": "server", "clientIdentifier": "aaa111", "accessToken": "tok-aaa111",
             "owned": True, "connections": [{"uri": self.a.url, "local": True, "relay": False}]},
            {"name": "Friend", "provides": "server", "clientIdentifier": "bbb222", "accessToken": "tok-bbb222",
             "owned": False, "connections": [{"uri": self.b.url, "local": False, "relay": False}]},
            {"name": "Impostor", "provides": "server", "clientIdentifier": "ccc333", "accessToken": "tok-ccc333",
             "owned": True, "presence": False, "connections": [
                 {"uri": self.c.url, "local": True, "relay": False},
                 {"uri": f"http://127.0.0.1:{dead_port()}", "local": False, "relay": False}]},
            {"name": "A phone", "provides": "client,player", "clientIdentifier": "phone"},
        ]

        def plextv(method, path, headers):
            if method == "POST" and path.startswith("/api/v2/pins"):
                return 201, {"id": 7, "code": "ABCD"}
            if path == "/api/v2/pins/7":
                return 200, {"id": 7, "authToken": "account-token"}
            if headers.get("X-Plex-Token") != "account-token":
                return 401, {}
            if path == "/api/v2/user":
                return 200, {"title": "Tester"}
            if path.startswith("/api/v2/resources"):
                return 200, servers
            return 404, {}
        self.plextv = Stub(plextv)

        self.ssh_calls: list[str] = []

        def fake_run(argv, input=None, **kw):
            self.ssh_calls.append(input)
            out = '{"returnValue": true, "state": "Active"}' if "getPowerState" in input else "closed\nlaunched\n"
            return CompletedProcess(argv, 0, out, "")

        key = os.path.join(self.tmp.name, "key")
        open(key, "w").close()
        self.cfg = Config(data_dir=self.tmp.name, plex_tv_url=self.plextv.url, tv_host="127.0.0.1",
                          tv_mac="aa:bb:cc:dd:ee:ff", tv_ssh_key=key, listen_port=0)
        self.tv = Tv(self.cfg, run=fake_run, sleep=lambda s: None, port_open=lambda h, p: True)
        self.app = App(self.cfg, tv=self.tv)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        self.base = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        for s in (self.a, self.b, self.c, self.plextv):
            s.close()
        self.tmp.cleanup()

    def call(self, path, body=None, header=True, auth=None):
        headers = {"X-Requested-With": "plyn-launcher"} if header else {}
        if auth:
            import base64
            headers["Authorization"] = "Basic " + base64.b64encode(auth.encode()).decode()
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers,
                                     method="POST" if body is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def sign_in(self):
        status, pin = self.call("/api/auth/pin", {})
        self.assertEqual((status, pin["code"]), (200, "ABCD"))
        self.assertIn("app.plex.tv/auth#?", pin["authUrl"])
        self.assertEqual(self.call(f"/api/auth/pin/{pin['id']}"), (200, {"done": True}))

    def test_sign_in_then_servers_are_verified_by_machine_identifier(self):
        self.assertFalse(self.call("/api/status")[1]["plex"]["signedIn"])
        self.sign_in()
        st = self.call("/api/status")[1]
        self.assertEqual((st["plex"]["signedIn"], st["plex"]["user"]), (True, "Tester"))
        servers = {s["name"]: s for s in self.call("/api/servers")[1]["servers"]}
        self.assertEqual(set(servers), {"Basement", "Friend", "Impostor"}, "players are not servers")
        self.assertTrue(servers["Basement"]["reachable"] and servers["Friend"]["reachable"])
        self.assertFalse(servers["Impostor"]["reachable"], "an address answering as another machine is not used")
        # /identity carries no token: only a verified address ever sees one.
        self.assertTrue(all("X-Plex-Token" not in h for m, p, h in self.c.seen))

    def test_an_unreachable_server_lists_every_address_tried_and_why(self):
        self.sign_in()
        servers = {s["name"]: s for s in self.call("/api/servers")[1]["servers"]}
        imp = servers["Impostor"]
        self.assertFalse(imp["reachable"])
        self.assertFalse(imp["plexTvSaysOnline"])
        by_kind = {a["kind"]: a for a in imp["attempts"]}
        self.assertEqual(set(by_kind), {"local", "remote"})
        self.assertEqual(by_kind["local"]["result"], "wrong-server")
        self.assertIn("zzz999", by_kind["local"]["detail"])
        self.assertEqual(by_kind["remote"]["result"], "failed")
        self.assertIn("refused", by_kind["remote"]["detail"].lower())
        self.assertIn("answered as another machine", imp["error"])
        self.assertIn("plex.tv also reports it offline", imp["error"])
        ok = servers["Basement"]
        self.assertEqual(ok["address"], self.a.url)
        self.assertEqual([a["result"] for a in ok["attempts"]], ["ok"])

    def test_search_groups_one_film_across_servers_and_keeps_an_edition_apart(self):
        self.sign_in()
        status, res = self.call("/api/search?q=film")
        self.assertEqual(status, 200)
        groups = sorted((g for g in res["groups"] if g["type"] == "movie"), key=lambda g: g["edition"])
        self.assertEqual(len(groups), 2)
        shows = [g for g in res["groups"] if g["type"] == "show"]
        self.assertEqual([(g["title"], g["subtitle"], [i["ratingKey"] for i in g["items"]]) for g in shows],
                         [("Series", "3 episodes", ["50", "80"])], "one show, on both servers")
        self.assertEqual([(i["serverName"], i["ratingKey"]) for i in groups[0]["items"]],
                         [("Basement", "10"), ("Basement", "11"), ("Friend", "77")])
        self.assertEqual(groups[1]["edition"], "Director's Cut")
        self.assertTrue(any(e.startswith("Impostor: none of 2 addresses answered") for e in res["errors"]), res["errors"])

    def test_continue_watching_is_one_row_per_title_newest_first(self):
        self.sign_in()
        status, res = self.call("/api/continue")
        self.assertEqual(status, 200)
        rows = [(g["type"], g["title"], g["subtitle"], [i["ratingKey"] for i in g["items"]], g["viewOffsetMs"])
                for g in res["groups"]]
        self.assertEqual(rows, [
            ("episode", "Series", "S1 · E2 · Two", ["82"], 300000),
            # Watched on Basement last, so Basement's copy leads and its resume point shows.
            ("movie", "Film", "", ["10", "77"], 600000)])
        self.assertEqual(res["groups"][0]["items"][0]["show"], "80", "an episode knows its show")
        self.assertEqual(res["groups"][0]["thumb"]["path"], "/library/metadata/80/thumb/1", "the show's poster")

    def test_a_shows_episodes_merge_across_servers_with_the_next_one_marked(self):
        self.sign_in()
        status, res = self.call("/api/episodes", {"items": [
            {"server": "aaa111", "ratingKey": "50"}, {"server": "bbb222", "ratingKey": "80"}]})
        self.assertEqual(status, 200, res)
        self.assertEqual([(s["season"], s["title"]) for s in res["seasons"]],
                         [(1, "Season 1"), (2, "Season 2"), (0, "Specials")], "specials last")
        s1 = res["seasons"][0]["episodes"]
        self.assertEqual([(e["index"], [i["serverName"] for i in e["items"]]) for e in s1],
                         [(1, ["Basement", "Friend"]), (2, ["Basement", "Friend"])])
        self.assertTrue(s1[0]["watched"], "watched on Basement, the more recent view")
        self.assertEqual((s1[1]["watched"], s1[1]["viewOffsetMs"]), (False, 300000))
        marked = [(e["season"], e["index"]) for s in res["seasons"] for e in s["episodes"] if e["nextUp"]]
        self.assertEqual(marked, [(1, 2)], "the episode in progress is next")
        self.assertEqual(self.call("/api/episodes", {"items": []})[0], 400)

    def test_an_episodes_versions_come_from_every_server_that_has_it(self):
        self.sign_in()
        status, res = self.call("/api/options", {"items": [
            {"server": "aaa111", "ratingKey": "52"}, {"server": "bbb222", "ratingKey": "82"}]})
        self.assertEqual(status, 200, res)
        self.assertEqual([(o["serverName"], [(v["resolution"], v["media"]) for v in o["versions"]]) for o in res["options"]],
                         [("Basement", [("1080p", 601), ("720p", 602)]), ("Friend", [("4K", None)])])
        self.assertEqual(res["options"][1]["versions"][0]["viewOffsetMs"], 300000)

    def test_an_episode_is_launched_by_its_own_rating_key(self):
        self.sign_in()
        status, res = self.call("/api/launch", {"server": "bbb222", "ratingKey": "82", "action": "play"})
        self.assertEqual(status, 200)
        for _ in range(200):
            job = self.call(f"/api/jobs/{res['job']}")[1]
            if job["state"] != "running":
                break
            threading.Event().wait(0.02)
        self.assertEqual(job["state"], "done", job["log"])
        self.assertIn('"plex":{"ratingKey":"82","action":"play","server":"bbb222"}', self.ssh_calls[-1])

    def test_options_are_one_entry_per_server_with_every_library_merged(self):
        self.sign_in()
        status, res = self.call("/api/options", {"items": [
            {"server": "aaa111", "ratingKey": "10", "library": "Movies"},
            {"server": "aaa111", "ratingKey": "11", "library": "4K Movies"},
            {"server": "bbb222", "ratingKey": "77", "library": "Movies"}]})
        self.assertEqual(status, 200)
        self.assertEqual([o["serverName"] for o in res["options"]], ["Basement", "Friend"])
        a, b = res["options"]
        self.assertEqual(a["libraries"], ["Movies", "4K Movies"])
        # Best first across both libraries, and each row names the item a launch must open.
        self.assertEqual([(v["id"], v["ratingKey"], v["media"], v["library"]) for v in a["versions"]],
                         [(503, "11", None, "4K Movies"), (501, "10", 501, "Movies"), (502, "10", 502, "Movies")])
        top = a["versions"][1]
        self.assertEqual((top["resolution"], top["hdr"], top["videoCodec"], top["audio"], top["mbps"], top["sizeGb"]),
                         ("4K", "Dolby Vision", "HEVC", "TrueHD 7.1", 58.0, 62.0))
        self.assertEqual(a["versions"][1]["viewOffsetMs"], 600000)
        self.assertEqual(a["versions"][0]["viewOffsetMs"], 0)
        self.assertEqual([v["resolution"] for v in b["versions"]], ["720p"])
        self.assertIsNone(a["error"])

    def test_launch_wakes_closes_and_sends_the_link(self):
        self.sign_in()
        status, res = self.call("/api/launch", {"server": "aaa111", "ratingKey": "10", "media": 502,
                                                "action": "play", "title": "Film"})
        self.assertEqual(status, 200)
        for _ in range(200):
            job = self.call(f"/api/jobs/{res['job']}")[1]
            if job["state"] != "running":
                break
            threading.Event().wait(0.02)
        self.assertEqual(job["state"], "done", job["log"])
        script = self.ssh_calls[-1]
        self.assertIn("closeByAppId", script)
        self.assertLess(script.index("closeByAppId"), script.index("applicationManager/launch"))
        payload = '{"id":"com.beb.plxnative","params":{"plex":{"ratingKey":"10","action":"play","server":"aaa111","media":"502"}}}'
        self.assertIn(f"'{payload}'", script)

    def test_the_page_picks_the_install_and_the_choice_outlives_a_restart(self):
        status = self.call("/api/status")[1]["tv"]
        self.assertEqual(status["appId"], "com.beb.plxnative")
        self.assertEqual([a["label"] for a in status["apps"]], ["Stable", "Debug"])
        self.assertEqual(self.call("/api/app", {"appId": "com.beb.plxnative.debug"}),
                         (200, {"appId": "com.beb.plxnative.debug"}))
        self.assertEqual(self.call("/api/app", {"appId": "com.example.other"})[0], 400)
        self.assertEqual(self.call("/api/app", {"appId": ["x"]})[0], 400)
        self.assertEqual(self.call("/api/status")[1]["tv"]["appId"], "com.beb.plxnative.debug")
        self.assertEqual(App(self.cfg, tv=self.tv).app_id, "com.beb.plxnative.debug")

        self.sign_in()
        res = self.call("/api/launch", {"server": "aaa111", "ratingKey": "10", "media": 502})[1]
        for _ in range(200):
            job = self.call(f"/api/jobs/{res['job']}")[1]
            if job["state"] != "running":
                break
            threading.Event().wait(0.02)
        self.assertEqual(job["state"], "done", job["log"])
        script = self.ssh_calls[-1]
        self.assertIn("[ -d /media/developer/apps/usr/palm/applications/com.beb.plxnative.debug ]", script)
        self.assertIn('''closeByAppId '{"id": "com.beb.plxnative.debug"}''', script)
        self.assertIn('''launch '{"id":"com.beb.plxnative.debug",''', script)

    def test_a_kept_alive_connection_survives_a_post_whose_body_the_route_ignores(self):
        """The browser reuses one connection: the sign-in POST's `{}` must not prefix the next request."""
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=10)
        try:
            headers = {"X-Requested-With": "plyn-launcher", "Content-Type": "application/json"}
            conn.request("POST", "/api/auth/pin", body=b"{}", headers=headers)
            r = conn.getresponse()
            pin = json.loads(r.read())
            self.assertEqual(r.status, 200)
            conn.request("GET", f"/api/auth/pin/{pin['id']}", headers=headers)
            r = conn.getresponse()
            self.assertEqual((r.status, json.loads(r.read())), (200, {"done": True}))
        finally:
            conn.close()

    def test_a_post_without_the_header_is_refused(self):
        self.assertEqual(self.call("/api/launch", {"ratingKey": "1"}, header=False)[0], 403)
        self.assertEqual(self.ssh_calls, [])

    def test_bad_values_never_reach_the_tv(self):
        for body in ({"ratingKey": "1; reboot"}, {"ratingKey": "1", "server": "x' y"},
                     {"ratingKey": "1", "media": "5'"}):
            self.assertEqual(self.call("/api/launch", body)[0], 400, body)
        self.assertEqual(self.ssh_calls, [])

    def test_thumb_proxies_library_images_only(self):
        self.sign_in()
        req = urllib.request.Request(self.base + "/api/thumb?server=aaa111&path=/library/metadata/10/thumb/1")
        with urllib.request.urlopen(req, timeout=10) as r:
            self.assertEqual((r.status, r.headers["Content-Type"]), (200, "image/jpeg"))
        self.assertEqual(self.call("/api/thumb?server=aaa111&path=/:/prefs")[0], 400)


class PasswordTests(unittest.TestCase):
    def test_password_is_required_when_set(self):
        with tempfile.TemporaryDirectory() as d:
            app = App(Config(data_dir=d, password="s3cret", dry_run=True, tv_host="10.0.0.2"))
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{httpd.server_port}"
            try:
                with self.assertRaises(urllib.error.HTTPError) as e:
                    urllib.request.urlopen(base + "/api/status", timeout=5)
                self.assertEqual(e.exception.code, 401)
                import base64
                req = urllib.request.Request(base + "/api/status", headers={
                    "Authorization": "Basic " + base64.b64encode(b"any:s3cret").decode()})
                with urllib.request.urlopen(req, timeout=5) as r:
                    self.assertEqual(r.status, 200)
            finally:
                httpd.shutdown()
                httpd.server_close()


class TvTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def cfg(self, **kw):
        base = dict(data_dir=self.tmp.name, tv_host="192.168.4.20", tv_mac="AA-BB-CC-DD-EE-FF",
                    tv_ssh_password="x", wake_timeout=60)
        return Config(**{**base, **kw})

    def test_link_values_are_checked(self):
        self.assertEqual(build_link("abc-123", "42", "open", None),
                         {"ratingKey": "42", "action": "open", "server": "abc-123"})
        self.assertEqual(build_link(None, " 42 ", "rewind", "7")["action"], "play")
        for bad in [("a", "4x"), ("a b", "4"), ("a", "")]:
            with self.assertRaises(TvError):
                build_link(*bad)
        with self.assertRaises(TvError):
            build_link("a", "1", "play", "-1")

    def test_a_key_path_docker_made_into_a_folder_is_named_as_such(self):
        folder = os.path.join(self.tmp.name, "id_ed25519")
        os.mkdir(folder)
        problems = self.cfg(tv_ssh_password="", tv_ssh_key=folder).problems()
        self.assertEqual(len(problems), 1)
        self.assertIn("is a folder, not a key", problems[0])
        self.assertIn("sudo docker compose", problems[0])
        self.assertIn("no SSH key", self.cfg(tv_ssh_password="", tv_ssh_key=folder + "x").problems()[0])

    def test_an_ssh_failure_reports_every_line_ssh_printed(self):
        def run(argv, **kw):
            return CompletedProcess(argv, 255, "", 'Load key "/ssh/id_ed25519": Is a directory\n'
                                    "root@tv: Permission denied (publickey,password).\n")
        tv = Tv(self.cfg(tv_ssh_password=""), run=run)
        with self.assertRaises(TvError) as e:
            tv.ssh("true", lambda m: None)
        self.assertIn("Is a directory", str(e.exception))
        self.assertIn("Permission denied", str(e.exception))

    def test_magic_packet(self):
        p = magic_packet("aa:bb:cc:dd:ee:ff")
        self.assertEqual(len(p), 102)
        self.assertEqual(p[:6], b"\xff" * 6)
        self.assertEqual(p[6:12], bytes.fromhex("aabbccddeeff"))

    def test_default_broadcasts_are_the_tvs_subnet_and_global(self):
        self.assertEqual(self.cfg().broadcasts, ("192.168.4.255", "255.255.255.255"))
        self.assertEqual(self.cfg(wol_broadcasts=("10.0.0.255",)).broadcasts, ("10.0.0.255",))

    def test_a_sleeping_tv_is_woken_until_ssh_answers(self):
        t = [0.0]
        opens = iter([False] * 10 + [True] * 100)
        packets = []

        def run(argv, input=None, **kw):
            return CompletedProcess(argv, 0, '{"state": "Active"}' if "getPowerState" in input else "launched", "")

        def sleep(s):
            t[0] += s
        tv = Tv(self.cfg(), run=run, sleep=sleep, clock=lambda: t[0],
                wol=lambda mac, b, port: packets.append(t[0]), port_open=lambda h, p: next(opens))
        log = []
        tv.launch(build_link("abc", "1"), log.append)
        self.assertGreaterEqual(len(packets), 2, "the packet is resent while the TV stays down")
        self.assertIn("The TV is awake.", log)

    def test_a_tv_that_never_wakes_fails_with_a_reason(self):
        t = [0.0]

        def sleep(s):
            t[0] += s
        tv = Tv(self.cfg(), run=None, sleep=sleep, clock=lambda: t[0], wol=lambda *a: None,
                port_open=lambda h, p: False)
        with self.assertRaisesRegex(TvError, "did not wake within 60 s"):
            tv.launch(build_link("abc", "1"), lambda m: None)

    def test_no_mac_means_no_wake(self):
        tv = Tv(self.cfg(tv_mac=""), port_open=lambda h, p: False)
        with self.assertRaisesRegex(TvError, "TV_MAC is not set"):
            tv.launch(build_link("abc", "1"), lambda m: None)

    def test_an_install_missing_from_the_tv_fails_at_once_and_is_named(self):
        scripts = []

        def run(argv, input=None, **kw):
            scripts.append(input)
            return CompletedProcess(argv, 0, '{"state": "Active"}' if "getPowerState" in input else "not-installed\n", "")
        tv = Tv(self.cfg(), run=run, sleep=lambda s: None, port_open=lambda h, p: True)
        with self.assertRaisesRegex(TvError, "com.beb.plxnative.debug is not installed on the TV"):
            tv.launch(build_link("abc", "1"), lambda m: None, "com.beb.plxnative.debug")
        launches = [x for x in scripts if "applicationManager/launch" in x]
        self.assertEqual(len(launches), 1, "a missing install is not retried")
        self.assertLess(launches[0].index("not-installed"), launches[0].index("closeByAppId"),
                        "nothing is closed before the install is known to be there")

    def test_app_id_adds_a_custom_install_to_the_menu(self):
        self.assertEqual(len(self.cfg().installs()), 2)
        self.assertEqual(self.cfg(app_id="com.example.fork").installs()[-1],
                         ("com.example.fork", "com.example.fork"))

    def test_scripts_match_the_repositorys_commands(self):
        c = close_script("com.beb.plxnative")
        self.assertIn("""luna-send -i luna://com.webos.applicationManager/closeByAppId '{"id": "com.beb.plxnative"}'""", c)
        self.assertIn("fuser -k /media/developer/apps/usr/palm/applications/com.beb.plxnative/plxnative", c)
        s = launch_script("com.beb.plxnative", {"ratingKey": "1", "action": "open"})
        self.assertTrue(s.startswith("luna-send -i luna://com.webos.applicationManager/launch '{"))
        self.assertIn("kill $LP", s)


def silent_port():
    """A loopback port that accepts connections and never answers: a dead Docker bridge, as a
    probe sees it. Returns (port, socket to close)."""
    import socket
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    return sock.getsockname()[1], sock


class ConnectionTests(unittest.TestCase):
    def test_a_dead_address_does_not_hold_up_one_that_answered(self):
        good = pms("m1", [], {})
        port, sock = silent_port()
        try:
            conns = [plexmod.Connection(f"http://127.0.0.1:{port}", True, False),
                     plexmod.Connection(good.url, True, False)]
            server = plexmod.Server("S", "m1", "t", True, conns)
            started = time.monotonic()
            uri, attempts = plexmod.pick_connection(server, timeout=5.0)
            self.assertEqual(uri, good.url)
            self.assertLess(time.monotonic() - started, 2.0, "the race did not wait out the dead address")
            by_uri = {a.uri: a.result for a in attempts}
            self.assertEqual(by_uri[good.url], "ok")
            self.assertEqual(by_uri[f"http://127.0.0.1:{port}"], "not-needed")
        finally:
            sock.close()
            good.close()

    def test_a_better_address_still_gets_the_grace_to_answer(self):
        local, remote = pms("m1", [], {}), pms("m1", [], {})
        try:
            conns = [plexmod.Connection(local.url, True, False), plexmod.Connection(remote.url, False, False)]
            uri, _ = plexmod.pick_connection(plexmod.Server("S", "m1", "t", True, conns), timeout=5.0)
            self.assertEqual(uri, local.url, "local outranks remote")
        finally:
            local.close()
            remote.close()

    def test_ignored_networks_are_never_tried_and_relays_are_never_ignored(self):
        from launcher.config import parse_networks
        resource = {"connections": [
            {"uri": "https://172-16-4-1.x.plex.direct:32400", "address": "172.16.4.1", "port": 32400, "local": True},
            {"uri": "https://192-168-1-20.x.plex.direct:32400", "address": "192.168.1.20", "port": 32400, "local": True},
            {"uri": "https://10-88-0-1.x.plex.direct:32400", "address": "10.88.0.1", "port": 32400, "local": True},
            {"uri": "https://relay.example:8443", "address": "172.16.9.9", "port": 8443, "relay": True}]}
        keep, drop = plexmod.connections_of(resource, parse_networks("172.16.0.0/12, 10.88.0.0/16"))
        self.assertEqual([c.address for c in keep], ["192.168.1.20", "192.168.1.20", "172.16.9.9"])
        self.assertEqual(sorted({c.address for c in drop}), ["10.88.0.1", "172.16.4.1"])
        server = plexmod.Server("S", "m1", "t", True, [], ignored=drop)
        _, attempts = plexmod.pick_connection(server)
        self.assertTrue(attempts and all(a.result == "ignored" for a in attempts))
        server.attempts = attempts
        server.summarize()
        self.assertIn("ignored by PLEX_IGNORE_NETWORKS", server.error)

    def test_a_malformed_network_stops_the_launcher(self):
        from launcher.config import parse_networks
        with self.assertRaises(SystemExit):
            parse_networks("172.16.0.0/12, not-a-network")


class GroupingTests(unittest.TestCase):
    def row(self, server, rk, title, year, guid="", guids=(), edition=""):
        return {"server": server, "serverName": server, "owned": True, "ratingKey": rk, "title": title,
                "year": year, "guid": guid, "guids": list(guids), "thumb": "", "library": "", "edition": edition}

    def test_rows_without_ids_group_by_title_and_year_only(self):
        groups = plexmod.group_rows([
            self.row("a", "1", "Heat", 1995), self.row("b", "2", "heat ", 1995), self.row("b", "3", "Heat", 1986)],
            ["a", "b"])
        self.assertEqual(sorted(len(g["items"]) for g in groups), [1, 2])

    def test_shared_external_id_links_a_chain(self):
        groups = plexmod.group_rows([
            self.row("a", "1", "X", 2000, "plex://movie/1", ["imdb://tt1"]),
            self.row("b", "2", "X", 2000, "", ["imdb://tt1", "tmdb://9"]),
            self.row("c", "3", "X (US)", 2000, "", ["tmdb://9"])], ["a", "b", "c"])
        self.assertEqual(len(groups), 1)
        self.assertEqual([i["server"] for i in groups[0]["items"]], ["a", "b", "c"])



class SsapStub:
    """LG's remote API as the launcher meets it: a WebSocket server that pairs (prompting until it
    is shown its key) and answers launcher, power and foreground requests."""

    def __init__(self, prompt="accept", key="key-1", signed_ok=True, close_works=True,
                 installed=("com.beb.plxnative", "com.beb.plxnative.debug")):
        import socket
        self.prompt, self.key, self.signed_ok, self.close_works = prompt, key, signed_ok, close_works
        self.installed = set(installed)
        self.foreground: str | None = None
        self.registrations: list[dict] = []
        self.requests: list[tuple[str, dict]] = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self.sock.close()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        with conn:
            raw = b""
            while b"\r\n\r\n" not in raw:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                raw += chunk
            head, _, rest = raw.partition(b"\r\n\r\n")
            key = next(l.split(":", 1)[1].strip() for l in head.decode().split("\r\n")
                       if l.lower().startswith("sec-websocket-key:"))
            conn.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                          "Connection: Upgrade\r\nSec-WebSocket-Accept: "
                          f"{ws.accept_for(key)}\r\n\r\n").encode())
            reader = ws._Reader(conn, rest)
            registered = [False]
            while True:
                try:
                    _, op, data = ws.read_frame(reader)
                except (ws.WsError, OSError):
                    return
                if op == ws.OP_CLOSE:
                    return
                for reply in self._answer(json.loads(data), registered):
                    conn.sendall(ws.encode_frame(ws.OP_TEXT, json.dumps(reply).encode(), mask=False))

    def _answer(self, msg, registered):
        rid = msg.get("id")
        if msg["type"] == "register":
            payload = msg["payload"]
            self.registrations.append(payload)
            if "signatures" in payload["manifest"] and not self.signed_ok:
                return [{"type": "error", "id": rid, "error": "500 Application error", "payload": {}}]
            ok = {"type": "registered", "id": rid, "payload": {"client-key": self.key}}
            if payload.get("client-key") == self.key:
                registered[0] = True
                return [ok]
            prompt = {"type": "response", "id": rid, "payload": {"pairingType": "PROMPT", "returnValue": True}}
            if self.prompt == "accept":
                registered[0] = True
                return [prompt, ok]
            if self.prompt == "deny":
                return [prompt, {"type": "error", "id": rid, "error": "403 User denied access", "payload": {}}]
            return [prompt]  # nobody answers
        uri = msg["uri"].removeprefix("ssap://")
        self.requests.append((uri, msg.get("payload") or {}))
        if not registered[0]:
            return [{"type": "error", "id": rid, "error": "401 insufficient permissions", "payload": {}}]
        app = (msg.get("payload") or {}).get("id")
        body: dict = {"returnValue": True}
        if uri == "system.launcher/launch":
            if app not in self.installed:
                body = {"returnValue": False, "errorCode": -101, "errorText": "no such app"}
            else:
                self.foreground = app
        elif uri == "system.launcher/close":
            if self.foreground != app:
                body = {"returnValue": False, "errorText": "app is not running"}
            elif self.close_works:
                self.foreground = None
        elif uri == "com.webos.applicationManager/getForegroundAppInfo":
            body["appId"] = self.foreground or "com.webos.app.home"
        elif uri == "com.webos.service.tvpower/power/getPowerState":
            body["state"] = "Active"
        return [{"type": "response", "id": rid, "payload": body}]


class PageTests(unittest.TestCase):
    def test_no_two_functions_in_the_page_share_a_name(self):
        """A second `function choose` silently replaced the picker's (or the switch's): the later
        declaration wins, and the switch then opened the picker with no film."""
        import collections
        import re
        page = open(os.path.join(os.path.dirname(__file__), "..", "launcher", "static", "index.html"),
                    encoding="utf-8").read()
        names = re.findall(r"^(?:async\s+)?function\s+(\w+)\s*\(", page, re.M)
        names += re.findall(r"^const\s+(\w+)\s*=", page, re.M)
        self.assertGreater(len(names), 10)
        self.assertEqual([n for n, c in collections.Counter(names).items() if c > 1], [])


class LgRemoteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # No SSH key anywhere: LG's remote API does not need one.
        self.cfg = Config(data_dir=self.tmp.name, tv_host="127.0.0.1", tv_mac="aa:bb:cc:dd:ee:ff",
                          tv_ssh_key=os.path.join(self.tmp.name, "absent"))
        self.state = State(self.tmp.name)

    def remote(self, stub, endpoints=None):
        self.addCleanup(stub.close)
        return LgRemote(self.cfg, self.state, endpoints=endpoints or [(False, stub.port)],
                        sleep=lambda s: None)

    def test_frames_of_every_length_class_round_trip(self):
        for n in (0, 1, 125, 126, 65535, 65536, 70000):
            data = bytes(i % 251 for i in range(n))
            for mask in (False, True):
                frame = ws.encode_frame(ws.OP_TEXT, data, mask)
                self.assertEqual(ws.read_frame(ws._Reader(None, frame)), (True, ws.OP_TEXT, data), (n, mask))

    def test_only_ssh_needs_a_key(self):
        self.assertEqual(self.cfg.problems("lg"), [])
        self.assertIn("no SSH key", self.cfg.problems("ssh")[0])

    def test_pairing_keeps_the_key_and_the_next_connection_is_not_prompted(self):
        stub = SsapStub()
        lg = self.remote(stub)
        first: list[str] = []
        lg.pair(first.append)
        self.assertEqual(self.state.get("lg_client_key"), "key-1")
        self.assertTrue(any("accept the prompt on the TV" in m for m in first), first)
        self.assertNotIn("client-key", stub.registrations[0])
        self.assertEqual(len(stub.registrations), 1, "the wake's power check must not prompt first")
        again: list[str] = []
        lg.pair(again.append)
        self.assertEqual(stub.registrations[-1]["client-key"], "key-1")
        self.assertFalse(any("prompt" in m for m in again), again)
        self.assertIn("system.notifications/createToast", [u for u, _ in stub.requests])

    def test_a_launch_closes_the_app_then_sends_the_link_as_its_parameters(self):
        stub = SsapStub()
        stub.foreground = "com.beb.plxnative.debug"
        log: list[str] = []
        self.remote(stub).launch(build_link("aaa111", "10", "play", 502), log.append, "com.beb.plxnative.debug")
        uris = [u for u, _ in stub.requests]
        self.assertLess(uris.index("system.launcher/close"), uris.index("system.launcher/launch"))
        self.assertEqual(dict(stub.requests)["system.launcher/launch"], {
            "id": "com.beb.plxnative.debug",
            "params": {"plex": {"ratingKey": "10", "action": "play", "server": "aaa111", "media": "502"}}})
        self.assertFalse(any("still in front" in m for m in log), log)
        self.assertIn("Sent. The TV should be on its way there.", log)

    def test_a_close_that_leaves_the_app_in_front_is_reported(self):
        stub = SsapStub(close_works=False)
        stub.foreground = "com.beb.plxnative"
        log: list[str] = []
        self.remote(stub).launch(build_link(None, "10"), log.append, "com.beb.plxnative")
        self.assertTrue(any("still in front after the close" in m for m in log), log)

    def test_a_refused_launch_names_the_reason_and_is_not_retried(self):
        stub = SsapStub(installed=("com.beb.plxnative",))
        with self.assertRaisesRegex(Refused, "would not launch com.beb.plxnative.debug: .*no such app"):
            self.remote(stub).launch(build_link(None, "10"), lambda m: None, "com.beb.plxnative.debug")
        self.assertEqual([u for u, _ in stub.requests].count("system.launcher/launch"), 1)

    def test_a_denied_prompt_fails_and_keeps_no_key(self):
        stub = SsapStub(prompt="deny")
        with self.assertRaisesRegex(Refused, "403 User denied access"):
            self.remote(stub).pair(lambda m: None)
        self.assertIsNone(self.state.get("lg_client_key"))

    def test_a_firmware_that_refuses_the_signature_is_sent_the_manifest_unsigned(self):
        stub = SsapStub(signed_ok=False)
        self.remote(stub).pair(lambda m: None)
        self.assertIn("signatures", stub.registrations[0]["manifest"])
        unsigned = stub.registrations[1]["manifest"]
        self.assertNotIn("signatures", unsigned)
        self.assertIn("READ_LGE_SDX", unsigned["permissions"])
        self.assertEqual(self.state.get("lg_client_key"), "key-1")

    def test_a_closed_secure_port_falls_back_to_plain_websocket(self):
        stub = SsapStub()
        self.remote(stub, endpoints=[(True, dead_port()), (False, stub.port)]).pair(lambda m: None)
        self.assertEqual(self.state.get("lg_client_key"), "key-1")

    def test_an_unreachable_api_says_what_to_check(self):
        lg = LgRemote(self.cfg, self.state, endpoints=[(False, dead_port())], sleep=lambda s: None,
                      port_open=lambda h, p: True)
        with self.assertRaisesRegex(TvError, "LG Connect Apps"):
            lg.launch(build_link(None, "10"), lambda m: None)

    def test_the_page_switches_to_lg_remote_and_launches_through_it(self):
        stub = SsapStub()
        app = App(self.cfg)
        app.lg = LgRemote(self.cfg, app.state, endpoints=[(False, stub.port)], sleep=lambda s: None)
        self.addCleanup(stub.close)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        base = f"http://127.0.0.1:{httpd.server_port}"

        def call(path, body=None):
            req = urllib.request.Request(base + path, method="POST" if body is not None else "GET",
                                         data=None if body is None else json.dumps(body).encode(),
                                         headers={"X-Requested-With": "plyn-launcher"})
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read() or b"{}")

        tv = call("/api/status")[1]["tv"]
        self.assertEqual((tv["control"], tv["configured"]), ("ssh", False), "SSH needs the key")
        self.assertEqual(call("/api/control", {"control": "telnet"})[0], 400)
        self.assertEqual(call("/api/control", {"control": "lg"}), (200, {"control": "lg"}))
        tv = call("/api/status")[1]["tv"]
        self.assertEqual((tv["control"], tv["configured"], tv["lgPaired"]), ("lg", True, False))

        job = call("/api/launch", {"server": "aaa111", "ratingKey": "10", "media": 501})[1]["job"]
        for _ in range(300):
            j = call(f"/api/jobs/{job}")[1]
            if j["state"] != "running":
                break
            time.sleep(0.02)
        self.assertEqual(j["state"], "done", j["log"])
        self.assertEqual(dict(stub.requests)["system.launcher/launch"]["params"]["plex"]["media"], "501")
        self.assertTrue(call("/api/status")[1]["tv"]["lgPaired"])
        self.assertEqual(App(self.cfg).control, "lg", "the choice outlives a restart")
        self.assertEqual(call("/api/lg/forget", {}), (200, {"lgPaired": False}))
        self.assertIsNone(app.state.get("lg_client_key"))


if __name__ == "__main__":
    unittest.main()
