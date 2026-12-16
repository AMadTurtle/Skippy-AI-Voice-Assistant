"""Tests for skippy_integrations using local mock servers (no real Jellyfin needed).

Run from the repo root:  python -m unittest discover -s tests -v
"""

import base64
import hashlib
import http.client
import json
import os
import re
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
from skippy_integrations import ir as ir_mod, spotify as spotify_mod  # noqa: E402
from skippy_integrations.spotify import Spotify  # noqa: E402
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


ID = lambda c: "spotify:%s:" + c * 22          # noqa: E731
TRACK, TRACK2 = ID("a") % "track", ID("b") % "track"
ALBUM, PLAYLIST, ARTIST = ID("c") % "album", ID("d") % "playlist", ID("e") % "artist"
SP_DEVICES = [
    {"id": "d1", "name": "Living Room Echo", "type": "Speaker", "is_active": True, "volume_percent": 40},
    {"id": "d2", "name": "Kitchen Speaker", "type": "Speaker", "is_active": False, "volume_percent": 20},
]
SP_ITEM = {"name": "Song A", "type": "track", "artists": [{"name": "Band"}], "duration_ms": 200_000}

IR_TV = {"name": "living room tv", "transmitter": "living_room", "commands": [
    {"name": "power", "protocol": "NEC", "code": "0x20DF10EF", "bits": 32},
    {"name": "volume_up", "protocol": "NEC", "code": "0x20DF40BF", "bits": 32},
    {"name": "volume_down", "protocol": "NEC", "code": "0x20DFC03F", "bits": 32},
    {"name": "hdmi_2", "protocol": "SAMSUNG", "code": "0xE0E0D02F", "bits": 32, "repeat": 1},
    {"name": "ac_cool", "protocol": "RAW", "code": "9000,4500,560,560,560,1690", "khz": 40},
]}
IR_BED = {"name": "bedroom tv", "transmitter": "living_room", "commands": [
    {"name": "power", "protocol": "SONY", "code": "0xA90", "bits": 12}]}


class Mock(BaseHTTPRequestHandler):
    """Plays the part of Jellyfin, Spotify, an ESP32 IR blaster and a generic REST app."""
    log = []
    token_posts = []
    expire_once = False
    spotify_fail = None   # (method, path suffix, status, reason)
    expected_challenge = None
    learn = None
    ir_fail = None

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
        # --- Spotify: API under /v1, accounts under /accounts ---
        if p == "/accounts/api/token":
            return self._spotify_token({k: v[0] for k, v in parse_qs(body).items()})
        if p.startswith("/v1/"):
            return self._spotify(p)
        # --- ESP32 IR blaster ---
        if p in ("/send", "/info", "/learn"):
            return self._ir(p)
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

    def _empty(self, code=204):
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _spotify_token(self, form):
        Mock.token_posts.append(form)
        grant = form.get("grant_type")
        if grant == "authorization_code":
            verifier = form.get("code_verifier", "")
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            if form.get("code") == "good-code" and verifier and challenge == Mock.expected_challenge:
                return self._reply(200, {"access_token": "access-1", "refresh_token": "refresh-1", "expires_in": 3600})
            return self._reply(400, {"error": "invalid_grant", "error_description": "bad code or verifier"})
        if grant == "refresh_token":
            if form.get("refresh_token") == "refresh-1":
                return self._reply(200, {"access_token": "access-1", "expires_in": 3600})
            if form.get("refresh_token") == "refresh-rot":
                return self._reply(200, {"access_token": "access-1", "refresh_token": "refresh-rot2", "expires_in": 3600})
        return self._reply(400, {"error": "invalid_grant"})

    def _spotify(self, p):
        if self.headers.get("Authorization") != "Bearer access-1":
            return self._reply(401, {"error": {"status": 401, "message": "Invalid access token"}})
        if Mock.expire_once:
            Mock.expire_once = False
            return self._reply(401, {"error": {"status": 401, "message": "The access token expired"}})
        fail = Mock.spotify_fail
        if fail and self.command == fail[0] and p.endswith(fail[1]):
            return self._reply(fail[2], {"error": {"status": fail[2], "message": "nope", "reason": fail[3]}})
        if p == "/v1/me":
            return self._reply(200, {"id": "caden", "display_name": "Caden", "product": "premium"})
        if p == "/v1/me/player/devices":
            return self._reply(200, {"devices": SP_DEVICES})
        if p == "/v1/me/player/queue" and self.command == "GET":
            return self._reply(200, {"currently_playing": SP_ITEM, "queue": [
                {"name": "Next One", "type": "track", "artists": [{"name": "Band"}]}, None,
                {"name": "Later", "type": "track", "artists": [{"name": "Band"}]}]})
        if p == "/v1/me/player" and self.command == "GET":
            return self._reply(200, {"device": SP_DEVICES[0], "is_playing": True, "progress_ms": 61_000,
                                     "shuffle_state": True, "repeat_state": "context", "item": SP_ITEM})
        if p == "/v1/me/playlists":
            return self._reply(200, {"items": [None, {"name": "Road Trip", "type": "playlist", "uri": PLAYLIST,
                                                      "owner": {"display_name": "Caden"}}]})
        if p == "/v1/search":
            return self._reply(200, {
                "tracks": {"items": [{"name": "Hello", "type": "track", "uri": TRACK, "artists": [{"name": "Adele"}]}]},
                "playlists": {"items": [None, {"name": "Hello Hits", "type": "playlist", "uri": PLAYLIST,
                                               "owner": {"display_name": "Spotify"}}]}})
        if re.match(r"^/v1/albums/\w{22}/tracks$", p):
            return self._reply(200, {"items": [{"uri": TRACK}, {"uri": TRACK2}]})
        m = re.match(r"^/v1/(tracks|albums|artists|playlists|shows|episodes)/\w{22}$", p)
        if m:
            return self._reply(200, {"name": "Hello" if m.group(1) == "tracks" else "25", "artists": [{"name": "Adele"}]})
        if p.startswith("/v1/me/player/") and self.command in ("PUT", "POST"):
            return self._empty()
        self._reply(404, {"error": {"status": 404, "message": "not found"}})

    def _ir(self, p):
        if self.headers.get("Authorization") != "Bearer esp-token":
            return self._reply(401, {"error": "unauthorized"})
        if p == "/info":
            return self._reply(200, {"name": "ir-test", "receiver": True})
        if p == "/learn":
            if Mock.learn is None:
                return self._reply(408, {"error": "no IR signal received"})
            return self._reply(200, Mock.learn)
        if Mock.ir_fail:
            return self._reply(400, {"error": Mock.ir_fail})
        return self._reply(200, {"ok": True})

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
        Mock.token_posts.clear()
        Mock.expire_once, Mock.spotify_fail = False, None
        Mock.expected_challenge, Mock.learn, Mock.ir_fail = None, None, None
        spotify_mod._tokens.clear()
        spotify_mod._pending.clear()
        self._patched = (Spotify.API, Spotify.ACCOUNTS, ir_mod.SEND_GAP)
        Spotify.API, Spotify.ACCOUNTS, ir_mod.SEND_GAP = self.base + "/v1", self.base + "/accounts", 0
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ConfigStore(Path(self.tmp.name) / "cfg.json")
        self.reg = Registry(self.store)

    def tearDown(self):
        Spotify.API, Spotify.ACCOUNTS, ir_mod.SEND_GAP = self._patched
        self.tmp.cleanup()

    def calls(self, method=None, path=None):
        return [e for e in Mock.log
                if (method is None or e[0] == method) and (path is None or e[1] == path)]

    def spotify(self, refresh="refresh-1", **kw):
        cfg = {"type": "spotify", "name": "Spotify", "enabled": True, "allow_control": True,
               "client_id": "c" * 32}
        cfg.update(kw)
        self.store.set_integration("spotify", cfg)
        if refresh:
            self.store.patch_integration("spotify", refresh_token=refresh)

    def ir(self, devices=None, **kw):
        cfg = {"type": "ir", "name": "IR remotes", "enabled": True, "allow_control": True,
               "transmitters": [{"name": "living_room", "url": self.base, "token": "esp-token"}],
               "devices": [IR_TV, IR_BED] if devices is None else devices}
        cfg.update(kw)
        self.store.set_integration("ir", cfg)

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


class WebBase(Base):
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


class WebUITests(WebBase):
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


class SpotifyTests(Base):
    def test_control_tools_hidden_without_allow_control(self):
        self.spotify(allow_control=False)
        names = set(self.reg.tools())
        self.assertTrue({"spotify_search", "spotify_now_playing", "spotify_devices",
                         "spotify_show_queue", "spotify_my_playlists"} <= names)
        for hidden in ("spotify_play", "spotify_queue", "spotify_playback", "spotify_set_volume", "spotify_modes"):
            self.assertNotIn(hidden, names)

    def test_search_skips_null_entries_and_returns_uris(self):
        self.spotify()
        out = self.reg.call("spotify_search", {"query": "hello"})
        self.assertIn(f"Hello by Adele uri={TRACK}", out)
        self.assertIn("Hello Hits (playlist by Spotify)", out)
        sent = self.calls("GET", "/v1/search")[0]
        self.assertEqual(sent[2]["q"], "hello")
        self.assertIn("track,album", sent[2]["type"])
        self.reg.call("spotify_search", {"query": "x", "type": "song"})
        self.assertEqual(self.calls("GET", "/v1/search")[1][2]["type"], "track")

    def test_now_playing_devices_queue_playlists(self):
        self.spotify()
        now = self.reg.call("spotify_now_playing", {})
        self.assertIn("Song A by Band, playing, 1:01 of 3:20, on Living Room Echo, volume 40", now)
        self.assertIn("shuffle on", now)
        self.assertIn("repeat context", now)
        devices = self.reg.call("spotify_devices", {})
        self.assertIn("Living Room Echo (speaker, active), volume 40", devices)
        self.assertIn("Kitchen Speaker (speaker), volume 20", devices)
        self.assertEqual(self.reg.call("spotify_show_queue", {}), "2 up next: Next One by Band; Later by Band")
        self.assertIn(f"Road Trip (playlist by Caden) uri={PLAYLIST}", self.reg.call("spotify_my_playlists", {}))

    def test_spoken_replies_have_no_uris(self):
        self.spotify()
        for out in (self.reg.call("spotify_now_playing", {}), self.reg.call("spotify_devices", {}),
                    self.reg.call("spotify_show_queue", {}),
                    self.reg.call("spotify_play", {"uri": TRACK}),
                    self.reg.call("spotify_queue", {"uris": f"{TRACK},{TRACK2}"})):
            self.assertNotIn("spotify:", out)

    def test_play_track_on_active_device(self):
        self.spotify()
        out = self.reg.call("spotify_play", {"uri": TRACK})
        self.assertEqual(out, "Started Hello by Adele on Living Room Echo.")
        put = self.calls("PUT", "/v1/me/player/play")[0]
        self.assertEqual(put[2], {"device_id": "d1"})
        self.assertEqual(json.loads(put[3]), {"uris": [TRACK]})

    def test_play_album_uses_context_and_named_device(self):
        self.spotify()
        out = self.reg.call("spotify_play", {"uri": ALBUM, "device": "kitchn speaker"})   # misheard name
        self.assertIn("on Kitchen Speaker", out)
        put = self.calls("PUT", "/v1/me/player/play")[0]
        self.assertEqual(put[2]["device_id"], "d2")
        self.assertEqual(json.loads(put[3]), {"context_uri": ALBUM})

    def test_default_device_from_config(self):
        self.spotify(default_device="kitchen")
        self.reg.call("spotify_play", {"uri": TRACK})
        self.assertEqual(self.calls("PUT", "/v1/me/player/play")[0][2]["device_id"], "d2")

    def test_unknown_device_lists_options(self):
        self.spotify()
        out = self.reg.call("spotify_play", {"uri": TRACK, "device": "garage"})
        self.assertTrue(out.startswith("Error: no device matches"), out)
        self.assertIn("Kitchen Speaker", out)
        self.assertFalse(self.calls("PUT"))

    def test_bad_uris_rejected_before_any_request(self):
        self.spotify()
        for bad in ("not-a-uri", "spotify:track:short", TRACK + "/../me", "https://evil.example/x",
                    f"{TRACK},spotify:user:abc", ""):
            out = self.reg.call("spotify_play", {"uri": bad})
            self.assertTrue(out.startswith("Error"), (bad, out))
        self.assertIn("one album", self.reg.call("spotify_play", {"uri": f"{TRACK},{ALBUM}"}))
        self.assertFalse(self.calls("PUT"))

    def test_queue_on_active_device(self):
        self.spotify()
        out = self.reg.call("spotify_queue", {"uris": f"{TRACK}, {TRACK2}"})
        self.assertEqual(out, "Added 2 to the end of the queue on Living Room Echo.")
        posts = self.calls("POST", "/v1/me/player/queue")
        self.assertEqual([(e[2]["uri"], e[2]["device_id"]) for e in posts], [(TRACK, "d1"), (TRACK2, "d1")])
        self.assertFalse(self.calls("PUT", "/v1/me/player/play"))

    def test_queue_on_idle_device_starts_first_track(self):
        self.spotify()
        out = self.reg.call("spotify_queue", {"uris": f"{TRACK},{TRACK2}", "device": "kitchen"})
        self.assertIn("Nothing was playing on Kitchen Speaker, so I started the first one", out)
        self.assertEqual(json.loads(self.calls("PUT", "/v1/me/player/play")[0][3]), {"uris": [TRACK]})
        self.assertEqual([e[2]["uri"] for e in self.calls("POST", "/v1/me/player/queue")], [TRACK2])

    def test_queue_album_expands_to_tracks(self):
        self.spotify()
        self.reg.call("spotify_queue", {"uris": ALBUM})
        self.assertEqual([e[2]["uri"] for e in self.calls("POST", "/v1/me/player/queue")], [TRACK, TRACK2])

    def test_queue_limits_and_unsupported_kinds(self):
        self.spotify()
        self.assertIn("only queue tracks", self.reg.call("spotify_queue", {"uris": PLAYLIST}))
        many = ",".join(f"spotify:track:{chr(97 + i % 26) * 22}" for i in range(30))
        self.assertIn("more than 25", self.reg.call("spotify_queue", {"uris": many}))
        self.assertFalse(self.calls("POST"))

    def test_queue_always_says_it_went_to_the_end(self):
        self.spotify()
        spec = {t["function"]["name"]: t["function"] for t in self.reg.ollama_specs()}
        self.assertIn("only add to the end", spec["spotify_queue"]["description"])   # the model is told up front
        out = self.reg.call("spotify_queue", {"uris": TRACK, "position": "next"})    # asked for "next" anyway
        self.assertEqual(out, "Added 1 to the end of the queue on Living Room Echo.")

    def test_results_keep_one_item_per_line(self):
        self.spotify()
        self.assertEqual(len(self.reg.call("spotify_devices", {}).splitlines()), 2)
        self.assertEqual(len(self.reg.call("spotify_search", {"query": "hello"}).splitlines()), 2)

    def test_transport_volume_and_modes(self):
        self.spotify()
        self.reg.call("spotify_playback", {"action": "pause"})
        self.assertEqual(self.calls("PUT", "/v1/me/player/pause")[0][2], {"device_id": "d1"})
        self.reg.call("spotify_playback", {"action": "resume"})
        self.assertEqual(self.calls("PUT", "/v1/me/player/play")[0][3], "")        # no body: just resume
        self.reg.call("spotify_playback", {"action": "next"})
        self.assertTrue(self.calls("POST", "/v1/me/player/next"))
        self.reg.call("spotify_playback", {"action": "previous"})
        self.assertTrue(self.calls("POST", "/v1/me/player/previous"))
        self.assertIn("Error", self.reg.call("spotify_playback", {"action": "explode"}))
        self.assertIn("volume to 100", self.reg.call("spotify_set_volume", {"level": 150}))
        self.assertEqual(self.calls("PUT", "/v1/me/player/volume")[0][2], {"volume_percent": "100", "device_id": "d1"})
        self.assertIn("shuffle on and repeat context",
                      self.reg.call("spotify_modes", {"shuffle": "on", "repeat": "context"}))
        self.assertEqual(self.calls("PUT", "/v1/me/player/shuffle")[0][2]["state"], "true")
        self.assertEqual(self.calls("PUT", "/v1/me/player/repeat")[0][2]["state"], "context")
        self.assertIn("Error", self.reg.call("spotify_modes", {"repeat": "forever"}))
        self.assertIn("Error", self.reg.call("spotify_modes", {}))

    def test_spotify_errors_become_plain_sentences(self):
        self.spotify()
        cases = [(("PUT", "/play", 403, "PREMIUM_REQUIRED"), "Premium"),
                 (("PUT", "/play", 404, "NO_ACTIVE_DEVICE"), "no Spotify device is active"),
                 (("PUT", "/play", 429, ""), "rate limiting"),
                 (("PUT", "/volume", 403, "VOLUME_CONTROL_DISALLOW"), "doesn't allow volume")]
        for fail, expect in cases:
            Mock.spotify_fail = fail
            tool, args = ("spotify_set_volume", {"level": 5}) if fail[1] == "/volume" else ("spotify_play", {"uri": TRACK})
            out = self.reg.call(tool, args)
            self.assertTrue(out.startswith("Error") and expect in out, (fail, out))

    def test_not_connected_and_revoked(self):
        self.spotify(refresh="")
        self.assertIn("isn't connected", self.reg.call("spotify_search", {"query": "x"}))
        self.assertFalse(Mock.token_posts)
        self.spotify(refresh="revoked")
        self.assertIn("press Connect Spotify again", self.reg.call("spotify_search", {"query": "x"}))

    def test_access_token_cached_then_refreshed_when_expired(self):
        self.spotify()
        self.reg.call("spotify_devices", {})
        self.reg.call("spotify_devices", {})
        self.assertEqual(len(Mock.token_posts), 1)                      # second call reused it
        self.assertEqual(Mock.token_posts[0]["grant_type"], "refresh_token")
        self.assertEqual(Mock.token_posts[0]["client_id"], "c" * 32)
        self.assertNotIn("client_secret", Mock.token_posts[0])          # PKCE: no secret anywhere
        Mock.expire_once = True
        self.assertIn("Living Room Echo", self.reg.call("spotify_devices", {}))
        self.assertEqual(len(Mock.token_posts), 2)                      # one forced refresh, then success

    def test_rotated_refresh_token_is_saved(self):
        self.spotify(refresh="refresh-rot")
        self.reg.call("spotify_devices", {})
        self.assertEqual(self.store.integration("spotify")["refresh_token"], "refresh-rot2")

    def test_connection_test(self):
        self.spotify()
        self.assertEqual(self.reg.get("spotify").test(),
                         "Connected as Caden, Premium. 2 devices available right now.")

    def test_validation_and_token_handling(self):
        base = {"type": "spotify", "enabled": True}
        with self.assertRaises(ConfigError):
            self.store.set_integration("spotify", {**base, "client_id": "has spaces!"})
        self.spotify()
        masked = self.store.masked()["integrations"]["spotify"]
        self.assertEqual(masked["refresh_token"], MASK)
        masked["default_device"] = "kitchen"
        self.store.set_integration("spotify", masked)                    # page saves with the mask
        self.assertEqual(self.store.integration("spotify")["refresh_token"], "refresh-1")
        self.store.set_integration("spotify", {**masked, "refresh_token": "evil"})   # browser can't set it
        self.assertEqual(self.store.integration("spotify")["refresh_token"], "refresh-1")
        self.store.set_integration("spotify", {**masked, "client_id": "d" * 32})     # new app, old login invalid
        self.assertEqual(self.store.integration("spotify")["refresh_token"], "")


class IRTests(Base):
    def sent(self):
        return [json.loads(e[3]) for e in self.calls("POST", "/send")]

    def test_tools_built_from_config(self):
        self.ir()
        spec = {t["function"]["name"]: t["function"] for t in self.reg.ollama_specs()}
        send = spec["ir_send"]
        self.assertIn("living room tv: power, volume_up, volume_down, hdmi_2, ac_cool", send["description"])
        self.assertIn("bedroom tv: power", send["description"])
        self.assertEqual(send["parameters"]["properties"]["device"]["enum"], ["living room tv", "bedroom tv"])
        self.assertEqual(send["parameters"]["required"], ["device", "command"])

    def test_send_is_a_control_tool_but_listing_is_not(self):
        self.ir(allow_control=False)
        self.assertEqual(set(self.reg.tools()), {"ir_list"})
        self.assertEqual(self.reg.call("ir_list", {}),
                         "living room tv: power, volume_up, volume_down, hdmi_2, ac_cool\nbedroom tv: power")
        self.ir(devices=[])
        self.assertEqual(self.reg.call("ir_list", {}), "No IR devices are set up yet.")
        self.assertEqual(set(self.reg.tools()), {"ir_list"})        # nothing to send to yet

    def test_send_known_protocol(self):
        self.ir()
        out = self.reg.call("ir_send", {"device": "living room tv", "command": "power"})
        self.assertEqual(out, "Sent power to living room tv.")
        self.assertEqual(self.sent(), [{"protocol": "NEC", "code": "0x20DF10EF", "bits": 32, "repeat": 0}])
        self.assertEqual(self.calls("POST", "/send")[0][4]["Authorization"], "Bearer esp-token")

    def test_send_repeat_frames_and_raw(self):
        self.ir()
        self.reg.call("ir_send", {"device": "living room tv", "command": "hdmi_2"})
        self.reg.call("ir_send", {"device": "living room tv", "command": "ac_cool"})
        self.assertEqual(self.sent(), [
            {"protocol": "SAMSUNG", "code": "0xE0E0D02F", "bits": 32, "repeat": 1},
            {"protocol": "RAW", "raw": [9000, 4500, 560, 560, 560, 1690], "khz": 40, "repeat": 0}])

    def test_times(self):
        self.ir()
        self.assertEqual(self.reg.call("ir_send", {"device": "living room tv", "command": "volume_up", "times": 5}),
                         "Sent volume up to living room tv 5 times.")
        self.assertEqual(len(self.sent()), 5)
        Mock.log.clear()
        self.reg.call("ir_send", {"device": "living room tv", "command": "volume_up", "times": 500})
        self.assertEqual(len(self.sent()), 20)

    def test_forgiving_names_but_never_guessing(self):
        self.ir()
        ok = [("the living room TV", "Volume Up"), ("living room television", "turn power"), ("bedroom", "power")]
        for device, command in ok:
            out = self.reg.call("ir_send", {"device": device, "command": command})
            self.assertTrue(out.startswith("Sent"), (device, command, out))
        n = len(self.sent())
        for device, command, expect in [("tv", "power", "no IR device matches"),       # two TVs: ask
                                        ("garage door", "power", "no IR device matches"),
                                        ("living room tv", "volume", "no command like"),   # up or down?
                                        ("living room tv", "explode", "no command like")]:
            out = self.reg.call("ir_send", {"device": device, "command": command})
            self.assertTrue(out.startswith("Error") and expect in out, (device, command, out))
        self.assertIn("Options: living room tv, bedroom tv", self.reg.call("ir_send", {"device": "tv", "command": "power"}))
        self.assertEqual(len(self.sent()), n)                               # nothing extra was sent

    def test_device_optional_when_there_is_only_one(self):
        self.ir(devices=[IR_TV])
        self.assertTrue(self.reg.call("ir_send", {"command": "power"}).startswith("Sent power"))

    def test_network_and_token_problems_are_readable(self):
        self.ir(transmitters=[{"name": "living_room", "url": self.base, "token": "wrong"}])
        self.assertIn("access denied", self.reg.call("ir_send", {"device": "living room tv", "command": "power"}))
        self.ir(transmitters=[{"name": "living_room", "url": "http://127.0.0.1:9", "token": "x"}], timeout=1)
        self.assertIn("can't reach", self.reg.call("ir_send", {"device": "living room tv", "command": "power"}))
        self.ir()
        Mock.ir_fail = "unknown protocol"
        self.assertTrue(self.reg.call("ir_send", {"device": "living room tv", "command": "power"}).startswith("Error"))

    def test_learn_known_and_raw_and_failures(self):
        self.ir()
        integ = self.reg.get("ir")
        Mock.learn = {"protocol": "NEC", "code": "0x20DF10EF", "bits": 32}
        self.assertEqual(integ.learn("living_room"),
                         {"protocol": "NEC", "code": "0x20DF10EF", "bits": 32, "khz": 38})
        self.assertEqual(self.calls("GET", "/learn")[0][2], {"timeout": "8000"})
        Mock.learn = {"protocol": "RAW", "raw": [9000, 4500, 560], "khz": 36}
        self.assertEqual(integ.learn("living_room"), {"protocol": "RAW", "code": "9000,4500,560", "bits": 0, "khz": 36})
        Mock.learn = None
        with self.assertRaisesRegex(Exception, "no IR signal received"):
            integ.learn("living_room")
        with self.assertRaisesRegex(Exception, "no transmitter called"):
            integ.learn("garage")

    def test_connection_test(self):
        self.ir()
        self.assertEqual(self.reg.get("ir").test(), "living_room is up (ir-test, can learn codes).")
        self.ir(transmitters=[{"name": "living_room", "url": self.base, "token": "esp-token"},
                              {"name": "den", "url": "http://127.0.0.1:9", "token": "x"}],
                devices=[], timeout=1)
        msg = self.reg.get("ir").test()
        self.assertIn("living_room is up", msg)
        self.assertIn("Problems: den:", msg)

    def test_validation(self):
        tx = [{"name": "a", "url": self.base, "token": "t"}]
        cmd = {"name": "power", "protocol": "NEC", "code": "0x1234"}
        dev = {"name": "tv", "transmitter": "a", "commands": [cmd]}
        bad = {
            "bad transmitter name": {"transmitters": [{"name": "Living Room", "url": self.base}]},
            "duplicate transmitter": {"transmitters": tx + tx},
            "missing url": {"transmitters": [{"name": "a", "url": ""}]},
            "ftp url": {"transmitters": [{"name": "a", "url": "ftp://x"}]},
            "unknown transmitter": {"transmitters": tx, "devices": [{**dev, "transmitter": "zzz"}]},
            "must choose transmitter": {"transmitters": tx + [{"name": "b", "url": self.base}],
                                        "devices": [{**dev, "transmitter": ""}]},
            "device name": {"transmitters": tx, "devices": [{**dev, "name": "<script>"}]},
            "duplicate device": {"transmitters": tx, "devices": [dev, dev]},
            "duplicate command": {"transmitters": tx, "devices": [{**dev, "commands": [cmd, cmd]}]},
            "hex": {"transmitters": tx, "devices": [{**dev, "commands": [{**cmd, "code": "xyz"}]}]},
            "protocol": {"transmitters": tx, "devices": [{**dev, "commands": [{**cmd, "protocol": "NE C"}]}]},
            "raw format": {"transmitters": tx, "devices": [{**dev, "commands": [{**cmd, "protocol": "raw", "code": "0x12"}]}]},
            "raw too big": {"transmitters": tx, "devices": [{**dev, "commands": [{**cmd, "protocol": "RAW", "code": "100,70000"}]}]},
        }
        for label, extra in bad.items():
            with self.assertRaises(ConfigError, msg=label):
                self.store.set_integration("ir", {"type": "ir", **extra})
        # a good one, with names normalised
        saved = self.store.set_integration("ir", {"type": "ir", "transmitters": tx, "devices": [
            {"name": "  Living   Room TV ", "transmitter": "A", "commands": [{**cmd, "name": "Volume Up", "protocol": "nec"}]}]})
        self.assertEqual(saved["devices"][0]["name"], "living room tv")
        self.assertEqual(saved["devices"][0]["commands"][0]["name"], "volume_up")
        self.assertEqual(saved["devices"][0]["commands"][0]["protocol"], "NEC")
        self.assertEqual(saved["devices"][0]["transmitter"], "a")

    def test_transmitter_tokens_masked_and_kept(self):
        self.ir()
        masked = self.store.masked()["integrations"]["ir"]
        self.assertEqual(masked["transmitters"][0]["token"], MASK)
        self.assertNotIn("esp-token", json.dumps(self.store.masked()))
        self.store.set_integration("ir", masked)                          # page saves with the mask
        self.assertEqual(self.store.integration("ir")["transmitters"][0]["token"], "esp-token")
        masked["transmitters"][0]["name"] = "renamed"                     # renaming loses the link: safer
        masked["devices"] = []
        self.store.set_integration("ir", masked)
        self.assertEqual(self.store.integration("ir")["transmitters"][0]["token"], "")

    def test_older_config_files_gain_the_new_cards(self):
        old = Path(self.tmp.name) / "old.json"
        old.write_text(json.dumps({"web": {"host": "127.0.0.1", "port": 8765, "token": ""},
                                   "integrations": {"jellyfin": {"type": "jellyfin", "name": "J", "enabled": True,
                                                                 "api_key": "k", "base_url": "http://x"}}}))
        store = ConfigStore(old)
        self.assertTrue({"jellyfin", "spotify", "ir"} <= set(store.snapshot()["integrations"]))
        self.assertEqual(store.integration("jellyfin")["api_key"], "k")      # untouched


class WebSpotifyIRTests(WebBase):
    def callback(self, port, query, host=None):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", "/spotify/callback?" + query, headers={"Host": host} if host else {})
        r = c.getresponse()
        return r.status, r.read().decode()

    def login(self, port):
        from urllib.parse import parse_qs as pq
        status, out = self.call(port, "GET", "/api/spotify/login?id=spotify")
        self.assertEqual(status, 200, out)
        parts = urlparse(out["url"])
        return out, {k: v[0] for k, v in pq(parts.query).items()}, parts

    def test_login_flow_end_to_end_with_pkce(self):
        self.spotify(refresh="")
        port = self.start()
        out, params, parts = self.login(port)
        self.assertEqual(f"{parts.scheme}://{parts.netloc}{parts.path}", self.base + "/accounts/authorize")
        redirect = f"http://127.0.0.1:{port}/spotify/callback"
        self.assertEqual(out["redirect_uri"], redirect)
        self.assertEqual(params["redirect_uri"], redirect)
        self.assertEqual(params["client_id"], "c" * 32)
        self.assertEqual(params["response_type"], "code")
        self.assertEqual(params["code_challenge_method"], "S256")
        self.assertIn("user-modify-playback-state", params["scope"])
        self.assertGreater(len(params["state"]), 20)
        Mock.expected_challenge = params["code_challenge"]

        status, page = self.callback(port, f"code=good-code&state={params['state']}")
        self.assertEqual(status, 200)
        self.assertIn("Connected", page)
        self.assertEqual(self.store.integration("spotify")["refresh_token"], "refresh-1")
        grant = Mock.token_posts[0]
        self.assertEqual((grant["grant_type"], grant["redirect_uri"], grant["client_id"]),
                         ("authorization_code", redirect, "c" * 32))
        self.assertNotIn("client_secret", grant)
        self.assertEqual(len(Mock.token_posts), 1)
        self.assertIn("Connected as Caden", self.reg.get("spotify").test())
        self.assertEqual(len(Mock.token_posts), 1)                    # login's access token was reused

        status, page = self.callback(port, f"code=good-code&state={params['state']}")      # replay
        self.assertEqual(status, 400)
        self.assertIn("expired or was already used", page)

    def test_login_failures_change_nothing(self):
        self.spotify()
        port = self.start()
        _, params, _ = self.login(port)
        Mock.expected_challenge = params["code_challenge"]
        status, page = self.callback(port, f"code=wrong&state={params['state']}")
        self.assertEqual(status, 400)
        self.assertIn("Spotify refused the login", page)
        status, page = self.callback(port, "code=good-code&state=made-up")
        self.assertEqual((status, "expired or was already used" in page), (400, True))
        status, page = self.callback(port, "error=access_denied&state=x")
        self.assertEqual((status, "access_denied" in page), (400, True))
        status, page = self.callback(port, "code=<script>alert(1)</script>&state=x")
        self.assertNotIn("<script>alert", page)
        self.assertEqual(self.store.integration("spotify")["refresh_token"], "refresh-1")

    def test_login_needs_client_id_and_loopback_host(self):
        self.spotify(client_id="", refresh="")
        port = self.start()
        status, out = self.call(port, "GET", "/api/spotify/login?id=spotify")
        self.assertEqual(status, 400)
        self.assertIn("Client ID", out["error"])
        status, _ = self.callback(port, "code=x&state=y", host="evil.example")
        self.assertEqual(status, 403)

    def test_login_endpoint_respects_token_but_callback_uses_state(self):
        self.spotify(refresh="")
        port = self.start(token="s3cret")
        self.assertEqual(self.call(port, "GET", "/api/spotify/login?id=spotify")[0], 401)
        status, out = self.call(port, "GET", "/api/spotify/login?id=spotify", headers={"Authorization": "Bearer s3cret"})
        self.assertEqual(status, 200)
        state = parse_qs(urlparse(out["url"]).query)["state"][0]
        Mock.expected_challenge = parse_qs(urlparse(out["url"]).query)["code_challenge"][0]
        self.assertEqual(self.callback(port, f"code=good-code&state={state}")[0], 200)   # no bearer header possible here

    def test_browser_cannot_set_the_refresh_token(self):
        self.spotify(refresh="")
        port = self.start()
        _, cfg = self.call(port, "GET", "/api/config")
        sp = cfg["integrations"]["spotify"]
        self.assertEqual(sp["refresh_token"], "")
        self.assertEqual(self.call(port, "PUT", "/api/integrations/spotify", {**sp, "refresh_token": "evil"})[0], 200)
        self.assertEqual(self.store.integration("spotify")["refresh_token"], "")

    def test_config_has_redirect_uri_and_new_cards(self):
        port = self.start()
        _, cfg = self.call(port, "GET", "/api/config")
        self.assertEqual(cfg["web"]["redirect_uri"], f"http://127.0.0.1:{port}/spotify/callback")
        self.assertTrue({"jellyfin", "nethub", "spotify", "ir"} <= set(cfg["integrations"]))
        self.assertNotIn("DELETE", json.dumps(cfg))

    def test_ir_learn_route(self):
        self.ir()
        port = self.start()
        Mock.learn = {"protocol": "SONY", "code": "0xA90", "bits": 12}
        status, out = self.call(port, "POST", "/api/ir/learn", {"integration": "ir", "transmitter": "living_room"})
        self.assertEqual((status, out["ok"], out["result"]["protocol"], out["result"]["code"]), (200, True, "SONY", "0xA90"))
        Mock.learn = None
        status, out = self.call(port, "POST", "/api/ir/learn", {"integration": "ir", "transmitter": "living_room"})
        self.assertEqual((status, out["ok"]), (200, False))
        self.assertIn("no IR signal", out["message"])
        status, out = self.call(port, "POST", "/api/ir/learn", {"integration": "jellyfin", "transmitter": "x"})
        self.assertEqual(status, 400)

    def test_ir_page_actions_and_saving_with_masked_token(self):
        self.ir()
        port = self.start()
        _, cfg = self.call(port, "GET", "/api/config")
        ir = cfg["integrations"]["ir"]
        self.assertEqual(ir["transmitters"][0]["token"], MASK)
        ir["devices"][0]["commands"].append({"name": "mute", "protocol": "NEC", "code": "0x20DF906F", "bits": 0,
                                             "repeat": 0, "khz": 38})
        self.assertEqual(self.call(port, "PUT", "/api/integrations/ir", ir)[0], 200)
        self.assertEqual(self.store.integration("ir")["transmitters"][0]["token"], "esp-token")
        status, out = self.call(port, "POST", "/api/tools/call",
                                {"name": "ir_send", "args": {"device": "living room tv", "command": "mute"}})
        self.assertEqual(out["result"], "Sent mute to living room tv.")
        self.assertEqual(json.loads(self.calls("POST", "/send")[-1][3])["code"], "0x20DF906F")


if __name__ == "__main__":
    unittest.main()
