"""Spotify: search, see what's playing, queue things up, and control your devices.

Setup (once):
  1. Create an app at https://developer.spotify.com/dashboard and add the Redirect URI
     shown on the Skippy settings page (it looks like http://127.0.0.1:8765/spotify/callback).
  2. Paste the app's Client ID into the Spotify card and save.
  3. Press "Connect Spotify" and approve access.

Login uses OAuth with PKCE, so there is no client secret to store. Only a refresh token
is saved (in the private config file); short-lived access tokens stay in memory.
Controlling playback needs a Spotify Premium account.
"""

import base64
import hashlib
import json
import re
import secrets
import threading
import time
from difflib import SequenceMatcher
from urllib.parse import urlencode

from .base import Integration, IntegrationError, Tool, http_request, parse_json

SCOPES = ("user-read-playback-state user-modify-playback-state user-read-currently-playing "
          "playlist-read-private user-read-private")
URI_RE = re.compile(r"^spotify:(track|album|artist|playlist|show|episode):([A-Za-z0-9]{22})$")
SEARCH_TYPES = {"song": "track", "track": "track", "album": "album", "artist": "artist",
                "playlist": "playlist", "podcast": "show", "show": "show"}
MAX_QUEUE_TRACKS = 25
TOKEN_FORM = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}

_pending = {}     # login state -> {iid, verifier, redirect_uri, expires}
_tokens = {}      # (integration id, refresh token) -> (access token, expiry time)
_lock = threading.Lock()


def _b64url(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


# ---------------------------------------------------------------------------
# Login flow, driven by the settings page
# ---------------------------------------------------------------------------
def begin_login(store, iid, redirect_uri):
    """Return the Spotify page the browser should open to approve access."""
    cfg = store.integration(iid)
    if not cfg or cfg.get("type") != "spotify":
        raise IntegrationError("there is no Spotify integration with that id")
    if not cfg.get("client_id"):
        raise IntegrationError("enter your Spotify Client ID and save first")
    verifier = _b64url(secrets.token_bytes(64))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    state = secrets.token_urlsafe(24)
    now = time.time()
    with _lock:
        for key in [k for k, v in _pending.items() if v["expires"] < now]:
            del _pending[key]
        _pending[state] = {"iid": iid, "verifier": verifier,
                           "redirect_uri": redirect_uri, "expires": now + 600}
    return Spotify.ACCOUNTS + "/authorize?" + urlencode({
        "client_id": cfg["client_id"], "response_type": "code", "redirect_uri": redirect_uri,
        "scope": SCOPES, "state": state,
        "code_challenge_method": "S256", "code_challenge": challenge})


def finish_login(store, state, code):
    """Trade the approval code for tokens and save the refresh token. Returns the id."""
    with _lock:
        pending = _pending.pop(state or "", None)
    if not pending or pending["expires"] < time.time():
        raise IntegrationError("that login link has expired or was already used; press Connect Spotify again")
    if not code:
        raise IntegrationError("Spotify didn't send back an approval code")
    cfg = store.integration(pending["iid"])
    if not cfg:
        raise IntegrationError("that integration no longer exists")
    status, text = http_request(
        "POST", Spotify.ACCOUNTS + "/api/token", headers=TOKEN_FORM, timeout=10, raw_errors=True,
        body=urlencode({"grant_type": "authorization_code", "code": code,
                        "redirect_uri": pending["redirect_uri"], "client_id": cfg.get("client_id", ""),
                        "code_verifier": pending["verifier"]}))
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        data = {}
    if status != 200 or not data.get("refresh_token"):
        why = data.get("error_description") or data.get("error") or f"HTTP {status}"
        raise IntegrationError(f"Spotify refused the login: {why}")
    store.patch_integration(pending["iid"], refresh_token=data["refresh_token"])
    with _lock:
        _tokens[(pending["iid"], data["refresh_token"])] = (
            data.get("access_token", ""), time.time() + int(data.get("expires_in", 3600)) - 30)
    return pending["iid"]


# ---------------------------------------------------------------------------
# Formatting (spoken-friendly: never include ids or type tags except in search lines)
# ---------------------------------------------------------------------------
def _artists(item):
    return ", ".join(a.get("name", "?") for a in (item.get("artists") or [])[:2])


def fmt_name(item):
    kind, name = item.get("type", "track"), item.get("name", "?")
    by = _artists(item)
    if kind in ("track", "episode") and by:
        return f"{name} by {by}"
    if kind == "album":
        return f"{name} (album{' by ' + by if by else ''})"
    if kind == "artist":
        return f"{name} (artist)"
    if kind == "playlist":
        owner = (item.get("owner") or {}).get("display_name")
        return f"{name} (playlist{' by ' + owner if owner else ''})"
    if kind == "show":
        return f"{name} (podcast)"
    return name


def fmt_result(item):
    return f"{fmt_name(item)} uri={item.get('uri')}"


def fmt_ms(ms):
    s = int((ms or 0) // 1000)
    return f"{s // 60}:{s % 60:02d}"


class Spotify(Integration):
    API = "https://api.spotify.com/v1"
    ACCOUNTS = "https://accounts.spotify.com"

    def __init__(self, iid, cfg):
        super().__init__(iid, cfg)
        self.client_id = cfg.get("client_id", "")
        self.refresh = cfg.get("refresh_token", "")

    # -- tokens ------------------------------------------------------------
    def _access_token(self, force=False):
        if not self.client_id or not self.refresh:
            raise IntegrationError("Spotify isn't connected yet. Open the settings page and press Connect Spotify")
        key = (self.id, self.refresh)
        with _lock:
            cached = _tokens.get(key)
        if cached and cached[1] > time.time() and not force:
            return cached[0]
        status, text = http_request(
            "POST", self.ACCOUNTS + "/api/token", headers=TOKEN_FORM, timeout=self.timeout, raw_errors=True,
            body=urlencode({"grant_type": "refresh_token", "refresh_token": self.refresh,
                            "client_id": self.client_id}))
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            data = {}
        if status != 200 or not data.get("access_token"):
            if data.get("error") == "invalid_grant":
                raise IntegrationError("Spotify login expired or was revoked; press Connect Spotify again")
            raise IntegrationError(f"couldn't refresh the Spotify login: {data.get('error_description') or status}")
        new_refresh = data.get("refresh_token")
        if new_refresh and new_refresh != self.refresh:       # Spotify may rotate it
            if self.store:
                self.store.patch_integration(self.id, refresh_token=new_refresh)
            with _lock:
                _tokens.pop(key, None)
            self.refresh, key = new_refresh, (self.id, new_refresh)
        with _lock:
            _tokens[key] = (data["access_token"], time.time() + int(data.get("expires_in", 3600)) - 30)
        return data["access_token"]

    # -- HTTP --------------------------------------------------------------
    def _call(self, method, path, params=None, body=None, _retried=False):
        url = self.API + path + (f"?{urlencode(params)}" if params else "")
        headers = {"Authorization": f"Bearer {self._access_token(force=_retried)}", "Accept": "application/json"}
        data = None
        if body is not None:
            data, headers["Content-Type"] = json.dumps(body), "application/json"
        status, text = http_request(method, url, headers=headers, body=data, timeout=self.timeout,
                                    verify=True, raw_errors=True)
        if status == 401 and not _retried:
            return self._call(method, path, params, body, _retried=True)
        if status < 400:
            return json.loads(text) if text.strip() else {}
        self._raise(status, text)

    @staticmethod
    def _raise(status, text):
        try:
            err = json.loads(text).get("error", {})
        except (json.JSONDecodeError, AttributeError, TypeError):
            err = {}
        reason = err.get("reason", "") if isinstance(err, dict) else ""
        message = err.get("message", "") if isinstance(err, dict) else ""
        if status == 429:
            raise IntegrationError("Spotify is rate limiting me; try again in a few seconds")
        if reason == "PREMIUM_REQUIRED":
            raise IntegrationError("Spotify only allows remote control on a Premium account")
        if reason == "NO_ACTIVE_DEVICE" or status == 404 and "device" in message.lower():
            raise IntegrationError("no Spotify device is active; open Spotify on a speaker, phone or computer first")
        if reason == "VOLUME_CONTROL_DISALLOW":
            raise IntegrationError("that device doesn't allow volume changes from here")
        if status in (401, 403):
            raise IntegrationError(f"Spotify denied the request ({status}): {message or 'check the connection'}")
        if status == 404:
            raise IntegrationError(f"Spotify couldn't find that ({message or 404})")
        raise IntegrationError(f"Spotify error {status}: {message[:150]}")

    # -- devices -----------------------------------------------------------
    def _devices(self):
        return self._call("GET", "/me/player/devices").get("devices", [])

    @staticmethod
    def _label(d):
        return f"{d.get('name', '?')} ({d.get('type', 'device').lower()}{', active' if d.get('is_active') else ''})"

    def _target(self, name=None):
        """Pick the device a command should go to. Always returns a device dict."""
        devices = self._devices()
        if not devices:
            raise IntegrationError("no Spotify devices are available; open Spotify on a speaker, phone or computer")
        wanted = (name or self.cfg.get("default_device") or "").strip().lower()
        if wanted:
            hits = [d for d in devices if wanted in d.get("name", "").lower()]
            if not hits:
                ranked = sorted(devices, key=lambda d: -SequenceMatcher(None, wanted, d.get("name", "").lower()).ratio())
                if SequenceMatcher(None, wanted, ranked[0].get("name", "").lower()).ratio() >= 0.6:
                    hits = [ranked[0]]
            if len(hits) == 1:
                return hits[0]
            if not hits:
                raise IntegrationError("no device matches that name. Available: "
                                       + "; ".join(self._label(d) for d in devices))
            devices = hits
        active = [d for d in devices if d.get("is_active")]
        if len(active) == 1:
            return active[0]
        if len(devices) == 1:
            return devices[0]
        raise IntegrationError("more than one device is possible, ask which one. Available: "
                               + "; ".join(self._label(d) for d in devices))

    # -- read tools --------------------------------------------------------
    def _search(self, a):
        kind = SEARCH_TYPES.get((a.get("type") or "").lower())
        params = {"q": a["query"], "type": kind or "track,album,artist,playlist",
                  "limit": 8 if kind else 4}
        found = self._call("GET", "/search", params)
        lines = []
        for bucket in ("tracks", "albums", "artists", "playlists", "shows"):
            for item in (found.get(bucket) or {}).get("items") or []:
                if item:                       # Spotify can return null entries
                    lines.append(fmt_result(item))
        return "\n".join(lines) or "Nothing found."

    def _now_playing(self, a):
        state = self._call("GET", "/me/player", {"additional_types": "episode"})
        item = state.get("item") if state else None
        if not item:
            return "Nothing is playing on Spotify."
        dev = state.get("device") or {}
        bits = [fmt_name(item), "playing" if state.get("is_playing") else "paused",
                f"{fmt_ms(state.get('progress_ms'))} of {fmt_ms(item.get('duration_ms'))}"]
        if dev.get("name"):
            bits.append(f"on {dev['name']}")
        if dev.get("volume_percent") is not None:
            bits.append(f"volume {dev['volume_percent']}")
        if state.get("shuffle_state"):
            bits.append("shuffle on")
        if state.get("repeat_state") not in (None, "off"):
            bits.append(f"repeat {state['repeat_state']}")
        return ", ".join(bits)

    def _list_devices(self, a):
        return "\n".join(self._label(d) + (f", volume {d['volume_percent']}" if d.get("volume_percent") is not None else "")
                         for d in self._devices()) or "No Spotify devices are available right now."

    def _show_queue(self, a):
        q = self._call("GET", "/me/player/queue")
        upcoming = [fmt_name(i) for i in q.get("queue", []) if i]
        if not upcoming:
            return "The Spotify queue is empty."
        return f"{len(upcoming)} up next: " + "; ".join(upcoming[:8]) \
            + (f"; and {len(upcoming) - 8} more" if len(upcoming) > 8 else "")

    def _my_playlists(self, a):
        items = self._call("GET", "/me/playlists", {"limit": 20}).get("items", [])
        return "\n".join(fmt_result(i) for i in items if i) or "No playlists found."

    # -- control tools -----------------------------------------------------
    @staticmethod
    def _uris(text):
        uris = [u.strip() for u in str(text).replace("\n", ",").split(",") if u.strip()]
        for u in uris:
            if not URI_RE.match(u):
                raise IntegrationError(f"{u!r} isn't a Spotify uri; search first and use the uri from the results")
        if not uris:
            raise IntegrationError("no uri given; search first")
        return uris

    def _name_of(self, uri):
        kind, ident = URI_RE.match(uri).groups()
        try:
            return fmt_name({**self._call("GET", f"/{kind}s/{ident}"), "type": kind})
        except IntegrationError:
            return "that"

    def _play(self, a):
        uris = self._uris(a["uri"])
        kinds = {URI_RE.match(u).group(1) for u in uris}
        device = self._target(a.get("device"))
        if len(uris) == 1 and kinds <= {"album", "artist", "playlist", "show"}:
            body = {"context_uri": uris[0]}
        elif kinds <= {"track", "episode"}:
            body = {"uris": uris[:MAX_QUEUE_TRACKS]}
        else:
            raise IntegrationError("play one album, artist, playlist or show at a time, or a list of tracks")
        self._call("PUT", "/me/player/play", {"device_id": device["id"]}, body)
        what = self._name_of(uris[0]) if len(uris) == 1 else f"{len(uris)} tracks"
        return f"Started {what} on {device['name']}."

    def _tracks_for(self, uri):
        kind, ident = URI_RE.match(uri).groups()
        if kind in ("track", "episode"):
            return [uri]
        if kind == "album":
            items = self._call("GET", f"/albums/{ident}/tracks", {"limit": 50}).get("items", [])
            tracks = [i["uri"] for i in items if i and i.get("uri")]
            if not tracks:
                raise IntegrationError("that album has no tracks")
            return tracks
        raise IntegrationError("I can only queue tracks, episodes and albums. To start a playlist or artist, use play")

    def _queue(self, a):
        uris = self._uris(a["uris"])
        tracks = []
        for u in uris:
            tracks.extend(self._tracks_for(u))
        if len(tracks) > MAX_QUEUE_TRACKS:
            raise IntegrationError(f"that's more than {MAX_QUEUE_TRACKS} tracks at once")
        device = self._target(a.get("device"))
        note = ""
        if not device.get("is_active"):
            # Spotify can only queue onto a device that is playing, so start the first track there.
            self._call("PUT", "/me/player/play", {"device_id": device["id"]}, {"uris": [tracks[0]]})
            tracks, note = tracks[1:], f"Nothing was playing on {device['name']}, so I started the first one. "
        for t in tracks:
            self._call("POST", "/me/player/queue", {"uri": t, "device_id": device["id"]})
        added = f"Added {len(tracks)} to the end of the queue on {device['name']}." if tracks else ""
        return (note + added).strip() or "Done."

    def _transport(self, a):
        action = (a.get("action") or "").lower()
        device = self._target(a.get("device"))
        p = {"device_id": device["id"]}
        if action == "pause":
            self._call("PUT", "/me/player/pause", p)
        elif action == "resume":
            self._call("PUT", "/me/player/play", p)
        elif action == "next":
            self._call("POST", "/me/player/next", p)
        elif action == "previous":
            self._call("POST", "/me/player/previous", p)
        else:
            raise IntegrationError("action must be pause, resume, next or previous")
        return f"Sent {action} to {device['name']}."

    def _volume(self, a):
        level = max(0, min(100, int(a["level"])))
        device = self._target(a.get("device"))
        self._call("PUT", "/me/player/volume", {"volume_percent": level, "device_id": device["id"]})
        return f"Set volume to {level} on {device['name']}."

    def _modes(self, a):
        device = self._target(a.get("device"))
        done = []
        if a.get("shuffle") not in (None, ""):
            on = str(a["shuffle"]).lower() in ("on", "true", "yes", "1")
            self._call("PUT", "/me/player/shuffle", {"state": str(on).lower(), "device_id": device["id"]})
            done.append(f"shuffle {'on' if on else 'off'}")
        if a.get("repeat") not in (None, ""):
            mode = str(a["repeat"]).lower()
            if mode not in ("off", "track", "context"):
                raise IntegrationError("repeat must be off, track or context")
            self._call("PUT", "/me/player/repeat", {"state": mode, "device_id": device["id"]})
            done.append(f"repeat {mode}")
        if not done:
            raise IntegrationError("say whether to change shuffle, repeat, or both")
        return f"Set {' and '.join(done)} on {device['name']}."

    # -- registry hooks ----------------------------------------------------
    def tools(self):
        p = self.id
        device = {"type": "string", "description": "Which Spotify device, e.g. 'kitchen speaker'. Optional."}
        return [
            Tool(f"{p}_search", "Search Spotify for songs, albums, artists, playlists or podcasts. Returns names with uris.",
                 self._search, {"query": {"type": "string", "description": "What to look for"},
                                "type": {"type": "string", "description": "Optional: song, album, artist, playlist or podcast"}},
                 ["query"]),
            Tool(f"{p}_now_playing", "Say what is playing on Spotify right now.", self._now_playing),
            Tool(f"{p}_devices", "List the Spotify devices (speakers, phones, computers) that can play music.", self._list_devices),
            Tool(f"{p}_show_queue", "Say what is queued up next on Spotify.", self._show_queue),
            Tool(f"{p}_my_playlists", "List the user's own Spotify playlists.", self._my_playlists),
            Tool(f"{p}_play", "Play something on Spotify. Search first and pass the uri from the results. "
                 "A song uri plays that song; an album, artist or playlist uri plays it as a whole.", self._play,
                 {"uri": {"type": "string", "description": "A spotify: uri from search results (several track uris may be comma-separated)"},
                  "device": device}, ["uri"], control=True),
            Tool(f"{p}_queue", "Add songs or an album to the Spotify queue without interrupting what is playing. "
                 "Spotify can only add to the end of the queue. Search first for uris.", self._queue,
                 {"uris": {"type": "string", "description": "One or more track or album uris, comma-separated"},
                  "device": device}, ["uris"], control=True),
            Tool(f"{p}_playback", "Pause, resume, skip or go back on Spotify.", self._transport,
                 {"action": {"type": "string", "description": "pause, resume, next or previous"}, "device": device},
                 ["action"], control=True),
            Tool(f"{p}_set_volume", "Set Spotify volume (0-100).", self._volume,
                 {"level": {"type": "integer", "description": "0 to 100"}, "device": device}, ["level"], control=True),
            Tool(f"{p}_modes", "Turn Spotify shuffle on or off and set repeat.", self._modes,
                 {"shuffle": {"type": "string", "description": "on or off"},
                  "repeat": {"type": "string", "description": "off, track or context (the whole album or playlist)"},
                  "device": device}, [], control=True),
        ]

    def test(self):
        me = self._call("GET", "/me")
        plan = {"premium": "Premium", "free": "Free (playback control needs Premium)"}.get(
            str(me.get("product", "")).lower(), "unknown plan")
        n = len(self._devices())
        return (f"Connected as {me.get('display_name') or me.get('id', 'your account')}, {plan}. "
                f"{n} device{'s' if n != 1 else ''} available right now.")
