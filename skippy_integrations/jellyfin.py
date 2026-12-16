"""Jellyfin: search the library, see what's playing, queue things up, and control playback.

Uses a Jellyfin API key (Dashboard > API Keys). Control tools (play, queue, pause,
volume...) only exist when "Allow control" is switched on for the integration.
"""

from difflib import SequenceMatcher
from urllib.parse import urlencode, quote

from .base import Integration, IntegrationError, Tool, http_request, parse_json

MEDIA_TYPES = {
    "movie": "Movie", "show": "Series", "series": "Series", "episode": "Episode",
    "music": "Audio,MusicAlbum", "song": "Audio", "album": "MusicAlbum",
}
MAX_QUEUE_ITEMS = 25
TRANSPORT = {"pause": "Pause", "resume": "Unpause", "stop": "Stop",
             "next": "NextTrack", "previous": "PreviousTrack"}


def fmt_name(i):
    """A title fit to be read aloud: no type tag, no id."""
    kind, name, year = i.get("Type", "?"), i.get("Name", "?"), i.get("ProductionYear")
    if kind == "Episode":
        name = f"{i.get('SeriesName', '?')} S{i.get('ParentIndexNumber', '?')}E{i.get('IndexNumber', '?')} - {name}"
    elif kind in ("Audio", "MusicAlbum") and i.get("Artists"):
        name = f"{name} by {', '.join(i['Artists'][:2])}"
    return f"{name}{f' ({year})' if year else ''}"


def fmt_item(i):
    """Search-result line for the model: title, type and the id it needs for later calls."""
    return f"{fmt_name(i)} [{i.get('Type', '?')}] id={i.get('Id')}"


def fmt_time(ticks):
    s = int((ticks or 0) // 10_000_000)
    return f"{s // 60}:{s % 60:02d}"


class Jellyfin(Integration):
    def __init__(self, iid, cfg):
        super().__init__(iid, cfg)
        self.key = cfg.get("api_key", "")
        self._uid = None

    # -- plumbing ----------------------------------------------------------
    def _req(self, method, path, params=None, body=None):
        if not self.base_url or not self.key:
            raise IntegrationError("Jellyfin needs a base URL and an API key")
        url = self.base_url + path + (f"?{urlencode(params)}" if params else "")
        headers = {"X-Emby-Token": self.key, "Accept": "application/json"}
        data = None
        if body is not None:
            import json
            data, headers["Content-Type"] = json.dumps(body), "application/json"
        status, text = http_request(method, url, headers=headers, body=data,
                                    timeout=self.timeout, verify=self.verify)
        return parse_json(text) if text.strip() else {}

    def _user_id(self):
        if self._uid:
            return self._uid
        users = self._req("GET", "/Users")
        want = (self.cfg.get("user") or "").lower()
        pick = next((u for u in users if u.get("Name", "").lower() == want), None) if want else None
        pick = pick or next((u for u in users if u.get("Policy", {}).get("IsAdministrator")), None) \
            or (users[0] if users else None)
        if not pick:
            raise IntegrationError("Jellyfin has no users")
        self._uid = pick["Id"]
        return self._uid

    def _players(self):
        return [s for s in self._req("GET", "/Sessions") if s.get("SupportsRemoteControl")]

    @staticmethod
    def _label(s):
        return f"{s.get('DeviceName', '?')} ({s.get('Client', '?')}, {s.get('UserName', '?')})"

    def _pick_player(self, name):
        players = self._players()
        if not players:
            raise IntegrationError("no Jellyfin players are online right now")
        if name:
            n = name.lower()
            hits = [p for p in players if n in self._label(p).lower()]
            if not hits:
                scored = sorted(players, key=lambda p: -SequenceMatcher(
                    None, n, p.get("DeviceName", "").lower()).ratio())
                if SequenceMatcher(None, n, scored[0].get("DeviceName", "").lower()).ratio() >= 0.6:
                    hits = [scored[0]]
            if len(hits) == 1:
                return hits[0]
            if not hits:
                raise IntegrationError("no player matches that name. Online players: "
                                       + "; ".join(self._label(p) for p in players))
            players = hits
        if len(players) == 1:
            return players[0]
        raise IntegrationError("more than one player is online, ask which one. Players: "
                               + "; ".join(self._label(p) for p in players))

    # -- read tools --------------------------------------------------------
    def _search(self, a):
        types = MEDIA_TYPES.get((a.get("media_type") or "").lower())
        params = {"searchTerm": a["query"], "Recursive": "true", "limit": 8,
                  "userId": self._user_id(),
                  "includeItemTypes": types or "Movie,Series,Episode,Audio,MusicAlbum"}
        items = self._req("GET", "/Items", params).get("Items", [])
        return "\n".join(fmt_item(i) for i in items) or "Nothing found."

    def _now_playing(self, a):
        lines = []
        for s in self._req("GET", "/Sessions"):
            item = s.get("NowPlayingItem")
            if item:
                ps = s.get("PlayState", {})
                state = "paused" if ps.get("IsPaused") else "playing"
                lines.append(f"{self._label(s)}: {fmt_name(item)}, {state}, "
                             f"{fmt_time(ps.get('PositionTicks'))} of {fmt_time(item.get('RunTimeTicks'))}")
        return "\n".join(lines) or "Nothing is playing."

    def _list_players(self, a):
        players = self._players()
        return "\n".join(self._label(p) + (" - playing" if p.get("NowPlayingItem") else " - idle")
                         for p in players) or "No players online."

    def _latest(self, a):
        n = max(1, min(int(a.get("count") or 8), 15))
        items = self._req("GET", f"/Users/{self._user_id()}/Items/Latest", {"limit": n})
        return "\n".join(fmt_item(i) for i in items) or "Nothing new."

    def _stats(self, a):
        c = self._req("GET", "/Items/Counts")
        return (f"{c.get('MovieCount', 0)} movies, {c.get('SeriesCount', 0)} shows, "
                f"{c.get('EpisodeCount', 0)} episodes, {c.get('SongCount', 0)} songs, "
                f"{c.get('AlbumCount', 0)} albums.")

    # -- control tools -----------------------------------------------------
    def _play(self, a):
        player = self._pick_player(a.get("player"))
        uid, item_id = self._user_id(), a["item_id"]
        found = self._req("GET", "/Items", {"ids": item_id, "userId": uid}).get("Items", [])
        if not found:
            raise IntegrationError("that item id doesn't exist; search again")
        item = found[0]
        if item.get("Type") == "Series":      # play what's next, else the first episode
            eps = self._req("GET", "/Shows/NextUp", {"seriesId": item_id, "userId": uid, "limit": 1}).get("Items") \
                or self._req("GET", f"/Shows/{quote(item_id)}/Episodes", {"userId": uid, "limit": 1}).get("Items", [])
            if not eps:
                raise IntegrationError("that show has no episodes")
            item = eps[0]
        self._req("POST", f"/Sessions/{quote(player['Id'])}/Playing",
                  {"playCommand": "PlayNow", "itemIds": item["Id"]})
        return f"Started {fmt_name(item)} on {player.get('DeviceName')}."

    # -- queue -------------------------------------------------------------
    def _expand(self, item_id, count):
        """Turn one search-result id into the playable items to queue.

        Shows become their next `count` episodes, albums become their tracks;
        anything else (movie, episode, song) is queued as is.
        """
        uid = self._user_id()
        found = self._req("GET", "/Items", {"ids": item_id, "userId": uid}).get("Items", [])
        if not found:
            raise IntegrationError(f"id {item_id} doesn't exist; search again")
        item = found[0]
        if item.get("Type") == "Series":
            nxt = self._req("GET", "/Shows/NextUp", {"seriesId": item_id, "userId": uid, "limit": 1}).get("Items", [])
            params = {"userId": uid, "limit": count}
            if nxt:
                params["startItemId"] = nxt[0]["Id"]
            eps = self._req("GET", f"/Shows/{quote(item_id)}/Episodes", params).get("Items", [])
            if not eps:
                raise IntegrationError("that show has no episodes")
            return eps[:count]
        if item.get("Type") == "MusicAlbum":
            tracks = self._req("GET", "/Items", {
                "parentId": item_id, "userId": uid, "Recursive": "true", "includeItemTypes": "Audio",
                "sortBy": "ParentIndexNumber,IndexNumber"}).get("Items", [])
            if not tracks:
                raise IntegrationError("that album has no tracks")
            return tracks
        return [item]

    def _queue(self, a):
        player = self._pick_player(a.get("player"))
        ids = [i.strip() for i in str(a["item_ids"]).replace(" ", ",").split(",") if i.strip()]
        if not ids:
            raise IntegrationError("no item ids given; search first")
        if len(ids) > MAX_QUEUE_ITEMS:
            raise IntegrationError(f"that's more than {MAX_QUEUE_ITEMS} items at once")
        count = max(1, min(int(a.get("episodes") or 1), 10))
        items = []
        for item_id in ids:
            items.extend(self._expand(item_id, count))
        items = items[:MAX_QUEUE_ITEMS]
        where = "next" if str(a.get("position", "end")).lower() in ("next", "front", "top") else "end"
        sid, device = quote(player["Id"]), player.get("DeviceName")
        names = [fmt_name(i) for i in items]
        shown = ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")

        if not player.get("NowPlayingItem"):
            # An idle player has no queue to add to, so start the first item and queue the rest.
            self._req("POST", f"/Sessions/{sid}/Playing", {"playCommand": "PlayNow", "itemIds": items[0]["Id"]})
            rest = items[1:]
            if rest:
                self._req("POST", f"/Sessions/{sid}/Playing",
                          {"playCommand": "PlayLast", "itemIds": ",".join(i["Id"] for i in rest)})
            return (f"Nothing was playing on {device}, so I started {names[0]}"
                    + (f" and queued {len(rest)} more." if rest else "."))

        self._req("POST", f"/Sessions/{sid}/Playing", {
            "playCommand": "PlayNext" if where == "next" else "PlayLast",
            "itemIds": ",".join(i["Id"] for i in items)})
        return f"Queued {shown} {'to play next' if where == 'next' else 'at the end of the queue'} on {device}."

    def _show_queue(self, a):
        if a.get("player"):
            players = [self._pick_player(a["player"])]
        else:
            players = self._players()
        players = [p for p in players if p.get("NowPlayingQueue")]
        if not players:
            return "Nothing is queued."
        out = []
        for p in players:
            ids = [q["Id"] for q in p["NowPlayingQueue"] if q.get("Id")]
            names = {}
            if ids:
                got = self._req("GET", "/Items", {"ids": ",".join(ids[:MAX_QUEUE_ITEMS]), "userId": self._user_id()})
                names = {i["Id"]: fmt_name(i) for i in got.get("Items", [])}
            playing = (p.get("NowPlayingItem") or {}).get("Id")
            upcoming = [names.get(i, "an item") for i in ids if i != playing]
            line = f"{self._label(p)}: {len(upcoming)} up next"
            if upcoming:
                line += ": " + "; ".join(upcoming[:8]) + (f"; and {len(upcoming) - 8} more" if len(upcoming) > 8 else "")
            out.append(line)
        return "\n".join(out)

    def _transport(self, a):
        player = self._pick_player(a.get("player"))
        cmd = TRANSPORT.get((a.get("action") or "").lower())
        if not cmd:
            raise IntegrationError("action must be one of: " + ", ".join(TRANSPORT))
        self._req("POST", f"/Sessions/{quote(player['Id'])}/Playing/{cmd}")
        return f"Sent {a['action']} to {player.get('DeviceName')}."

    def _volume(self, a):
        player = self._pick_player(a.get("player"))
        level = max(0, min(100, int(a["level"])))
        self._req("POST", f"/Sessions/{quote(player['Id'])}/Command",
                  body={"Name": "SetVolume", "Arguments": {"Volume": str(level)}})
        return f"Set volume to {level} on {player.get('DeviceName')}."

    # -- registry hooks ----------------------------------------------------
    def tools(self):
        p = self.id
        player = {"type": "string", "description": "Which player/device, e.g. 'living room TV'. Optional if only one is online."}
        return [
            Tool(f"{p}_search", "Search the Jellyfin library for movies, shows, episodes or music. Returns titles with ids.",
                 self._search, {"query": {"type": "string", "description": "Title or name to look for"},
                                "media_type": {"type": "string", "description": "Optional: movie, show, episode, music, song or album"}},
                 ["query"]),
            Tool(f"{p}_now_playing", "Say what is currently playing on Jellyfin and where.", self._now_playing),
            Tool(f"{p}_list_players", "List Jellyfin players/devices that can be controlled right now.", self._list_players),
            Tool(f"{p}_latest", "List recently added items in Jellyfin.", self._latest,
                 {"count": {"type": "integer", "description": "How many (default 8)"}}),
            Tool(f"{p}_library_stats", "How many movies, shows, episodes and songs the Jellyfin library has.", self._stats),
            Tool(f"{p}_play", "Play an item on a Jellyfin player. Search first to get the item id.", self._play,
                 {"item_id": {"type": "string", "description": "Id from a search result"}, "player": player},
                 ["item_id"], control=True),
            Tool(f"{p}_queue", "Add things to a Jellyfin player's queue without interrupting what is playing. "
                 "Search first to get ids. A show queues its next episodes, an album queues its tracks. "
                 "If the player is idle, the first item starts playing.", self._queue,
                 {"item_ids": {"type": "string", "description": "One or more ids from search results, comma-separated"},
                  "position": {"type": "string", "description": "'next' to play right after the current item, or 'end' (default) for the end of the queue"},
                  "episodes": {"type": "integer", "description": "For a show: how many episodes to queue (default 1, max 10)"},
                  "player": player},
                 ["item_ids"], control=True),
            Tool(f"{p}_show_queue", "Say what is queued up next on Jellyfin players.", self._show_queue,
                 {"player": player}),
            Tool(f"{p}_playback", "Pause, resume, stop, or skip on a Jellyfin player.", self._transport,
                 {"action": {"type": "string", "description": "pause, resume, stop, next or previous"}, "player": player},
                 ["action"], control=True),
            Tool(f"{p}_set_volume", "Set the volume of a Jellyfin player (0-100).", self._volume,
                 {"level": {"type": "integer", "description": "0 to 100"}, "player": player},
                 ["level"], control=True),
        ]

    def test(self):
        info = parse_json(http_request("GET", self.base_url + "/System/Info/Public",
                                       headers={"Accept": "application/json"},
                                       timeout=self.timeout, verify=self.verify)[1])
        sessions = self._req("GET", "/Sessions")       # needs a valid API key
        user = self._user_id()
        return (f"Connected to {info.get('ServerName', 'Jellyfin')} {info.get('Version', '')}. "
                f"API key works ({len(sessions)} sessions, user id {user[:8]}…).")
