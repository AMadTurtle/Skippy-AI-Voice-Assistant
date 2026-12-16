"""Tests for skippy_integrations using local mock servers (no real Jellyfin needed).

Run from the repo root:  python -m unittest discover -s tests -v
"""

import http.client
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from skippy_integrations import ConfigError, ConfigStore, Registry, start_web_ui  # noqa: E402
from skippy_integrations.store import MASK  # noqa: E402

SESSIONS = [
    {"Id": "s1", "DeviceName": "Living Room TV", "Client": "Android TV", "UserName": "caden",
     "SupportsRemoteControl": True,
     "NowPlayingItem": {"Id": "m1", "Name": "Arrival", "Type": "Movie", "ProductionYear": 2016,
                        "RunTimeTicks": 69_600_000_000},
     "PlayState": {"IsPaused": False, "PositionTicks": 12_000_000_000},
     "NowPlayingQueue": [{"Id": "m1"}, {"Id": "m2"}, {"Id": "m3"}]},
    {"Id": "s2", "DeviceName": "Bedroom Roku", "Client": "Roku", "UserName": "caden",
     "SupportsRemoteControl": True},
    {"Id": "s3", "DeviceName": "Web Browser", "Client": "Web", "UserName": "caden",
     "SupportsRemoteControl": False},
]


class Mock(BaseHTTPRequestHandler):
    """Plays the part of both Jellyfin and a generic REST app."""
    log = []

    def log_message(self, *a):
        pass

    def _reply(self, code, obj=None, headers=None):
        body = json.dumps(obj if obj is not None else {}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _handle(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n).decode() if n else ""
        Mock.log.append((self.command, u.path, q, body, dict(self.headers)))
        p = u.path
        if p == "/System/Info/Public":
            return self._reply(200, {"ServerName": "TestJelly", "Version": "10.9"})
        if p.startswith(("/Sessions", "/Users", "/Items", "/Shows")):
            if self.headers.get("X-Emby-Token") != "good-key":
                return self._reply(401)
        if p == "/Users":
            return self._reply(200, [{"Id": "u1abcdef12", "Name": "caden", "Policy": {"IsAdministrator": True}}])
        if p == "/Sessions" and self.command == "GET":
            return self._reply(200, SESSIONS)
        if p == "/Items" and "searchTerm" in q:
            return self._reply(200, {"Items": [
                {"Id": "m1", "Name": "Arrival", "Type": "Movie", "ProductionYear": 2016},
                {"Id": "e1", "Name": "Pilot", "Type": "Episode", "SeriesName": "Lost",
                 "ParentIndexNumber": 1, "IndexNumber": 1}]})
        if p == "/Items" and "parentId" in q:
            return self._reply(200, {"Items": [
                {"Id": "t1", "Name": "Track One", "Type": "Audio"},
                {"Id": "t2", "Name": "Track Two", "Type": "Audio"}]})
        if p == "/Items" and "ids" in q:
            names = {"m1": "Arrival", "m2": "Dune", "m3": "Sicario"}
            items = []
            for i in q["ids"].split(","):
                kind = {"sr1": "Series", "al1": "MusicAlbum"}.get(i, "Movie")
                items.append({"Id": i, "Name": names.get(i, "Thing"), "Type": kind})
            return self._reply(200, {"Items": items})
        if p == "/Shows/sr1/Episodes":
            n = int(q.get("limit", 1))
            return self._reply(200, {"Items": [
                {"Id": f"ep{i}", "Name": f"E{i}", "Type": "Episode", "SeriesName": "Show",
                 "ParentIndexNumber": 2, "IndexNumber": i} for i in range(3, 3 + n)]})
        if p == "/Shows/NextUp":
            return self._reply(200, {"Items": [{"Id": "ep9", "Name": "Next", "Type": "Episode",
                                                "SeriesName": "Show", "ParentIndexNumber": 2, "IndexNumber": 3}]})
        if p.startswith("/Sessions/"):
            return self._reply(204 if False else 200, {})
        # --- generic REST app ---
        if p == "/redirect":
            return self._reply(302, {}, {"Location": "http://evil.example/steal"})
        if p == "/denied":
            return self._reply(401)
        if p == "/":
            return self._reply(200, {"status": "up"})
        if p.startswith("/api/"):
            return self._reply(200, {"path": p, "query": q, "body": body,
                                     "auth": self.headers.get("Authorization"),
                                     "x_api": self.headers.get("X-Api-Key")})
        self._reply(404)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _handle


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Mock)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        Mock.log.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ConfigStore(Path(self.tmp.name) / "cfg.json")
        self.reg = Registry(self.store)

    def tearDown(self):
        self.tmp.cleanup()

    def jelly(self, **kw):
        cfg = {"type": "jellyfin", "name": "Jellyfin", "enabled": True, "allow_control": True,
               "base_url": self.base, "api_key": "good-key"}
        cfg.update(kw)
        self.store.set_integration("jellyfin", cfg)

    def rest(self, actions=(), **kw):
        cfg = {"type": "rest", "name": "NetHub", "enabled": True, "allow_control": True,
               "base_url": self.base, "auth": {"type": "none"}, "actions": list(actions)}
        cfg.update(kw)
        self.store.set_integration("nethub", cfg)


class StoreTests(Base):
    def test_file_is_private_and_secrets_masked(self):
        self.jelly()
        mode = stat.S_IMODE(os.stat(self.store.path).st_mode)
        self.assertEqual(mode, 0o600)
        self.assertEqual(self.store.masked()["integrations"]["jellyfin"]["api_key"], MASK)
        self.assertEqual(self.store.integration("jellyfin")["api_key"], "good-key")

    def test_masked_value_keeps_stored_secret(self):
        self.jelly()
        masked = self.store.masked()["integrations"]["jellyfin"]
        masked["user"] = "someone"
        self.store.set_integration("jellyfin", masked)
        self.assertEqual(self.store.integration("jellyfin")["api_key"], "good-key")
        self.assertEqual(self.store.integration("jellyfin")["user"], "someone")

    def test_validation(self):
        bad = [
            ("Bad Id", {"type": "rest"}),
            ("x", {"type": "ftp"}),
            ("x", {"type": "rest", "base_url": "file:///etc/passwd"}),
            ("x", {"type": "rest", "actions": [{"name": "A B", "path": "/"}]}),
            ("x", {"type": "rest", "actions": [{"name": "ok", "path": "no-slash"}]}),
            ("x", {"type": "rest", "actions": [{"name": "ok", "path": "/", "method": "TRACE"}]}),
            ("x", {"type": "rest", "actions": [{"name": "a", "path": "/"}, {"name": "a", "path": "/"}]}),
        ]
        for iid, data in bad:
            with self.assertRaises(ConfigError, msg=str((iid, data))):
                self.store.set_integration(iid, data)

    def test_persists_across_instances(self):
        self.jelly(name="Mine")
        again = ConfigStore(self.store.path)
        self.assertEqual(again.integration("jellyfin")["name"], "Mine")


class JellyfinTests(Base):
    def test_disabled_integration_has_no_tools(self):
        self.jelly(enabled=False)
        self.assertEqual(self.reg.tools(), {})

    def test_control_tools_hidden_without_allow_control(self):
        self.jelly(allow_control=False)
        names = set(self.reg.tools())
        self.assertIn("jellyfin_search", names)
        self.assertNotIn("jellyfin_play", names)
        self.assertNotIn("jellyfin_set_volume", names)
        self.assertEqual(self.reg.call("jellyfin_play", {"item_id": "m1"}), "Error: there is no tool called jellyfin_play.")

    def test_search_and_now_playing(self):
        self.jelly()
        out = self.reg.call("jellyfin_search", {"query": "arr"})
        self.assertIn("Arrival (2016) [Movie] id=m1", out)
        self.assertIn("Lost S1E1 - Pilot", out)
        now = self.reg.call("jellyfin_now_playing", {})
        self.assertIn("Living Room TV", now)
        self.assertIn("Arrival", now)
        self.assertIn("20:00 of 116:00", now)
        sent = [h for (_, p, _, _, h) in Mock.log if p == "/Sessions"][0]
        self.assertEqual(sent["X-Emby-Token"], "good-key")

    def test_only_controllable_players_listed(self):
        self.jelly()
        out = self.reg.call("jellyfin_list_players", {})
        self.assertIn("Living Room TV", out)
        self.assertIn("Bedroom Roku", out)
        self.assertNotIn("Web Browser", out)

    def test_play_picks_player_by_fuzzy_name(self):
        self.jelly()
        out = self.reg.call("jellyfin_play", {"item_id": "m1", "player": "bedroom"})
        self.assertIn("Bedroom Roku", out)
        post = [e for e in Mock.log if e[0] == "POST"][0]
        self.assertEqual(post[1], "/Sessions/s2/Playing")
        self.assertEqual(post[2], {"playCommand": "PlayNow", "itemIds": "m1"})

    def test_play_series_uses_next_up_episode(self):
        self.jelly()
        out = self.reg.call("jellyfin_play", {"item_id": "sr1", "player": "living"})
        self.assertIn("Show S2E3", out)
        post = [e for e in Mock.log if e[0] == "POST"][0]
        self.assertEqual(post[2]["itemIds"], "ep9")

    def posts(self):
        return [e for e in Mock.log if e[0] == "POST"]

    def test_queue_at_end_by_default(self):
        self.jelly()
        out = self.reg.call("jellyfin_queue", {"item_ids": "m2,m3", "player": "living room"})
        self.assertIn("Queued Dune, Sicario at the end of the queue on Living Room TV", out)
        post = self.posts()[0]
        self.assertEqual(post[1], "/Sessions/s1/Playing")
        self.assertEqual(post[2], {"playCommand": "PlayLast", "itemIds": "m2,m3"})

    def test_queue_next(self):
        self.jelly()
        out = self.reg.call("jellyfin_queue", {"item_ids": "m2", "position": "next", "player": "tv"})
        self.assertIn("to play next", out)
        self.assertEqual(self.posts()[0][2]["playCommand"], "PlayNext")

    def test_queue_to_idle_player_starts_first_and_queues_rest(self):
        self.jelly()
        out = self.reg.call("jellyfin_queue", {"item_ids": "m2,m3", "player": "bedroom"})
        self.assertIn("Nothing was playing on Bedroom Roku", out)
        self.assertIn("queued 1 more", out)
        sent = [(e[1], e[2]) for e in self.posts()]
        self.assertEqual(sent, [("/Sessions/s2/Playing", {"playCommand": "PlayNow", "itemIds": "m2"}),
                                ("/Sessions/s2/Playing", {"playCommand": "PlayLast", "itemIds": "m3"})])

    def test_queue_show_expands_to_episodes(self):
        self.jelly()
        out = self.reg.call("jellyfin_queue", {"item_ids": "sr1", "episodes": 3, "player": "tv"})
        self.assertIn("Show S2E3", out)
        self.assertEqual(self.posts()[0][2]["itemIds"], "ep3,ep4,ep5")
        start = [e for e in Mock.log if e[1] == "/Shows/sr1/Episodes"][0]
        self.assertEqual(start[2]["startItemId"], "ep9")      # begins at the next-up episode

    def test_queue_album_expands_to_tracks(self):
        self.jelly()
        self.reg.call("jellyfin_queue", {"item_ids": "al1", "player": "tv"})
        self.assertEqual(self.posts()[0][2]["itemIds"], "t1,t2")

    def test_queue_rejects_bad_input(self):
        self.jelly()
        self.assertIn("Error", self.reg.call("jellyfin_queue", {"item_ids": "  ,", "player": "tv"}))
        self.assertIn("more than 25", self.reg.call(
            "jellyfin_queue", {"item_ids": ",".join(f"x{i}" for i in range(30)), "player": "tv"}))
        self.assertIn("Error", self.reg.call("jellyfin_queue", {"item_ids": "m1"}))   # two players, none named
        self.assertFalse(self.posts())

    def test_queue_needs_allow_control_but_show_queue_does_not(self):
        self.jelly(allow_control=False)
        names = set(self.reg.tools())
        self.assertNotIn("jellyfin_queue", names)
        self.assertIn("jellyfin_show_queue", names)

    def test_show_queue(self):
        self.jelly()
        out = self.reg.call("jellyfin_show_queue", {})
        self.assertIn("Living Room TV", out)
        self.assertIn("2 up next: Dune; Sicario", out)        # the playing item (m1) is excluded
        self.assertNotIn("Bedroom", out)                      # no queue there
        self.assertIn("Dune", self.reg.call("jellyfin_show_queue", {"player": "tv"}))
        self.assertEqual(self.reg.call("jellyfin_show_queue", {"player": "bedroom"}), "Nothing is queued.")

    def test_spoken_replies_have_no_type_tags_or_ids(self):
        self.jelly()
        replies = [
            self.reg.call("jellyfin_now_playing", {}),
            self.reg.call("jellyfin_play", {"item_id": "m1", "player": "bedroom"}),
            self.reg.call("jellyfin_queue", {"item_ids": "m2,m3", "player": "tv"}),
            self.reg.call("jellyfin_show_queue", {}),
        ]
        for r in replies:
            self.assertNotRegex(r, r"\[(Movie|Episode|Audio|Series|MusicAlbum)\]|id=", r)
        self.assertIn("id=m1", self.reg.call("jellyfin_search", {"query": "arr"}))   # search keeps ids for the model

    def test_ambiguous_player_asks_which(self):
        self.jelly()
        out = self.reg.call("jellyfin_playback", {"action": "pause"})
        self.assertTrue(out.startswith("Error: more than one player"))
        self.assertFalse([e for e in Mock.log if e[0] == "POST"])

    def test_transport_and_volume(self):
        self.jelly()
        self.assertIn("Sent pause", self.reg.call("jellyfin_playback", {"action": "pause", "player": "tv"}))
        self.assertEqual([e[1] for e in Mock.log if e[0] == "POST"], ["/Sessions/s1/Playing/Pause"])
        self.assertIn("volume to 100", self.reg.call("jellyfin_set_volume", {"level": 250, "player": "tv"}))
        vol = [e for e in Mock.log if e[1] == "/Sessions/s1/Command"][0]
        self.assertEqual(json.loads(vol[3]), {"Name": "SetVolume", "Arguments": {"Volume": "100"}})
        self.assertIn("Error", self.reg.call("jellyfin_playback", {"action": "explode", "player": "tv"}))

    def test_bad_key_gives_plain_error_not_exception(self):
        self.jelly(api_key="wrong")
        out = self.reg.call("jellyfin_search", {"query": "x"})
        self.assertTrue(out.startswith("Error: access denied"), out)

    def test_unreachable_server(self):
        self.jelly(base_url="http://127.0.0.1:9", timeout=1)
        self.assertTrue(self.reg.call("jellyfin_now_playing", {}).startswith("Error:"))

    def test_connection_test(self):
        self.jelly()
        msg = self.reg.get("jellyfin").test()
        self.assertIn("TestJelly", msg)


class RestTests(Base):
    ACTIONS = [
        {"name": "lookup", "description": "Look up a device", "method": "GET",
         "path": "/api/devices/{name}", "query": "verbose={verbose}"},
        {"name": "rename", "description": "Rename a device", "method": "POST",
         "path": "/api/rename", "body": '{"room": "{room}"}'},
        {"name": "reboot", "description": "Reboot the hub", "method": "POST",
         "path": "/api/reboot", "confirm": True},
    ]

    def test_tool_schema_from_placeholders(self):
        self.rest(self.ACTIONS)
        spec = {t["function"]["name"]: t["function"]["parameters"] for t in self.reg.ollama_specs()}
        self.assertEqual(set(spec["nethub_lookup"]["properties"]), {"name", "verbose"})
        self.assertEqual(spec["nethub_rename"]["required"], ["room"])

    def test_get_works_and_values_are_encoded(self):
        self.rest(self.ACTIONS)
        out = self.reg.call("nethub_lookup", {"name": "a/b c", "verbose": "1&x=2"})
        self.assertIn("/api/devices/a%2Fb%20c", out)
        self.assertIn('"query":{"verbose":"1&x=2"}', out)

    def test_dot_segments_rejected(self):
        self.rest(self.ACTIONS)
        out = self.reg.call("nethub_lookup", {"name": "..", "verbose": "1"})
        self.assertTrue(out.startswith("Error:"), out)
        self.assertFalse([e for e in Mock.log if e[1].startswith("/api/devices")])

    def test_json_body_escaping(self):
        self.rest(self.ACTIONS)
        self.reg.call("nethub_rename", {"room": 'kitchen", "admin": "true'})
        body = json.loads([e for e in Mock.log if e[1] == "/api/rename"][0][3])
        self.assertEqual(body, {"room": 'kitchen", "admin": "true'})   # stayed one string

    def test_missing_param(self):
        self.rest(self.ACTIONS)
        self.assertIn("missing", self.reg.call("nethub_lookup", {"name": "x"}))

    def test_control_actions_need_allow_control(self):
        self.rest(self.ACTIONS, allow_control=False)
        self.assertEqual(set(self.reg.tools()), {"nethub_lookup"})

    def test_voice_confirmation_enforced_in_code(self):
        self.rest(self.ACTIONS)
        self.assertIn("Cancelled", self.reg.call("nethub_reboot", {}))                       # no callback
        self.assertIn("Cancelled", self.reg.call("nethub_reboot", {}, confirm=lambda p: False))
        self.assertFalse([e for e in Mock.log if e[1] == "/api/reboot"])
        asked = []
        out = self.reg.call("nethub_reboot", {}, confirm=lambda p: asked.append(p) or True)
        self.assertTrue(out.startswith("OK"), out)
        self.assertIn("Reboot the hub", asked[0])
        self.assertTrue(self.reg.call("nethub_reboot", {}, skip_confirm=True).startswith("OK"))

    def test_auth_modes(self):
        for auth, check in [
            ({"type": "bearer", "token": "tok"}, lambda r: "Bearer tok" in r),
            ({"type": "header", "header_name": "X-Api-Key", "header_value": "k1"}, lambda r: '"x_api":"k1"' in r),
            ({"type": "basic", "username": "u", "password": "p"}, lambda r: "Basic dTpw" in r),
        ]:
            self.rest([self.ACTIONS[0]], auth=auth)
            self.assertTrue(check(self.reg.call("nethub_lookup", {"name": "x", "verbose": "1"})), auth)

    def test_redirects_not_followed_and_errors_readable(self):
        self.rest(test_path="/redirect")
        self.assertIn("redirected", self.reg.get("nethub").cfg and self._test_error())
        self.rest(test_path="/denied")
        self.assertIn("access denied", self._test_error())
        self.assertFalse([e for e in Mock.log if "evil" in str(e)])

    def _test_error(self):
        from skippy_integrations.base import IntegrationError
        try:
            self.reg.get("nethub").test()
        except IntegrationError as e:
            return str(e)
        return ""

    def test_connection_test_ok(self):
        self.rest()
        self.assertIn("HTTP 200", self.reg.get("nethub").test())


class WebUITests(Base):
    def start(self, **web):
        data = self.store.snapshot()
        data["web"].update({"host": "127.0.0.1", "port": 0, **web})
        self.store._data = data
        url = start_web_ui(self.store, self.reg)
        self.assertTrue(url, "web ui should start")
        return int(url.rstrip("/").rsplit(":", 1)[1])

    def call(self, port, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        h = {"X-Skippy": "1", "Content-Type": "application/json"}
        h.update(headers or {})
        h = {k: v for k, v in h.items() if v is not None}
        c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
        r = c.getresponse()
        raw = r.read()
        try:
            return r.status, json.loads(raw)
        except ValueError:
            return r.status, raw

    def test_page_and_config_never_leak_secrets(self):
        self.jelly()
        port = self.start()
        status, page = self.call(port, "GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"Skippy Integrations", page)
        status, cfg = self.call(port, "GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertNotIn("good-key", json.dumps(cfg))
        self.assertEqual(cfg["integrations"]["jellyfin"]["api_key"], MASK)
        names = {t["name"] for t in cfg["integrations"]["jellyfin"]["tools"]}
        self.assertIn("jellyfin_play", names)

    def test_save_roundtrip_and_validation_errors(self):
        port = self.start()
        _, cfg = self.call(port, "GET", "/api/config")
        j = cfg["integrations"]["jellyfin"]
        j.update(enabled=True, base_url=self.base, api_key="good-key", allow_control=False)
        status, out = self.call(port, "PUT", "/api/integrations/jellyfin", j)
        self.assertEqual(status, 200, out)
        self.assertEqual(self.store.integration("jellyfin")["api_key"], "good-key")
        self.assertIn("jellyfin_search", self.reg.tools())          # live, no restart
        status, out = self.call(port, "PUT", "/api/integrations/jellyfin", {**j, "base_url": "ftp://x"})
        self.assertEqual(status, 400)
        status, out = self.call(port, "POST", "/api/integrations/jellyfin/test", {})
        self.assertTrue(out["ok"], out)

    def test_rest_actions_saved_and_runnable_from_page(self):
        port = self.start()
        body = {"type": "rest", "name": "NetHub", "enabled": True, "allow_control": True,
                "base_url": self.base, "auth": {"type": "none"}, "actions": RestTests.ACTIONS}
        self.assertEqual(self.call(port, "PUT", "/api/integrations/nethub", body)[0], 200)
        status, out = self.call(port, "POST", "/api/tools/call",
                                {"name": "nethub_lookup", "args": {"name": "x", "verbose": "1"}})
        self.assertEqual(status, 200)
        self.assertIn("/api/devices/x", out["result"])
        self.assertEqual(self.call(port, "DELETE", "/api/integrations/nethub")[0], 200)
        self.assertIsNone(self.store.integration("nethub"))

    def test_csrf_and_dns_rebinding_blocked(self):
        self.jelly()
        port = self.start()
        put = ("PUT", "/api/integrations/jellyfin", {"type": "jellyfin", "enabled": True})
        self.assertEqual(self.call(port, *put, headers={"X-Skippy": None})[0], 403)        # no custom header
        self.assertEqual(self.call(port, *put, headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.call(port, "GET", "/api/config", headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(self.call(port, "GET", "/", headers={"Host": "evil.example"})[0], 403)

    def test_token_protection(self):
        port = self.start(token="s3cret")
        self.assertEqual(self.call(port, "GET", "/api/config")[0], 401)
        self.assertEqual(self.call(port, "GET", "/api/config", headers={"Authorization": "Bearer nope"})[0], 401)
        self.assertEqual(self.call(port, "GET", "/api/config", headers={"Authorization": "Bearer s3cret"})[0], 200)
        _, cfg = self.call(port, "GET", "/api/config", headers={"Authorization": "Bearer s3cret"})
        self.assertNotIn("s3cret", json.dumps(cfg))

    def test_refuses_lan_binding_without_token(self):
        data = self.store.snapshot()
        data["web"].update({"host": "0.0.0.0", "port": 0, "token": ""})
        self.store._data = data
        self.assertIsNone(start_web_ui(self.store, self.reg))

    def test_unknown_routes_and_oversized_body(self):
        port = self.start()
        self.assertEqual(self.call(port, "GET", "/etc/passwd")[0], 404)
        self.assertEqual(self.call(port, "PUT", "/api/integrations/x", {"pad": "a" * 300_000})[0], 400)


if __name__ == "__main__":
    unittest.main()
