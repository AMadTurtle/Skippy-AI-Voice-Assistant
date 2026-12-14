"""Persistent config for integrations and the settings web page.

The file holds API keys, so it is created with owner-only permissions (0600) and
lives outside the repository (default ~/.config/skippy/integrations.json, override
with the SKIPPY_CONFIG environment variable). Secrets are never sent to the browser:
they are masked, and a masked value sent back means "keep the stored secret".
"""

import copy
import json
import os
import re
import tempfile
import threading
from pathlib import Path

DEFAULT_PATH = Path(os.environ.get("SKIPPY_CONFIG",
                                   Path.home() / ".config" / "skippy" / "integrations.json"))
MASK = "********"
SECRET_KEYS = {"api_key", "token", "password", "header_value"}
ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
ACTION_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
TYPES = ("jellyfin", "rest")

DEFAULT_AUTH = {"type": "none", "token": "", "header_name": "", "header_value": "",
                "username": "", "password": ""}

DEFAULTS = {
    "web": {"host": "127.0.0.1", "port": 8765, "token": ""},
    "integrations": {
        "jellyfin": {
            "type": "jellyfin", "name": "Jellyfin", "enabled": False,
            "allow_control": False, "base_url": "http://jellyfin.local:8096",
            "api_key": "", "user": "", "verify_tls": True, "timeout": 8,
        },
        "nethub": {
            "type": "rest", "name": "NetHub", "enabled": False,
            "allow_control": False, "base_url": "", "auth": dict(DEFAULT_AUTH),
            "verify_tls": True, "timeout": 8, "test_path": "/", "actions": [],
        },
    },
}


class ConfigError(ValueError):
    pass


def _mask(obj):
    if isinstance(obj, dict):
        return {k: (MASK if k in SECRET_KEYS and isinstance(v, str) and v else _mask(v))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [_mask(v) for v in obj]
    return obj


def _restore_secrets(new, old):
    """Where the browser sent back the mask, keep the stored secret."""
    if isinstance(new, dict):
        old = old if isinstance(old, dict) else {}
        return {k: (old.get(k, "") if k in SECRET_KEYS and v == MASK else _restore_secrets(v, old.get(k)))
                for k, v in new.items()}
    return new


def _bool(v):
    return v is True or (isinstance(v, str) and v.lower() in ("1", "true", "yes", "on"))


def _clean_text(v, limit, field):
    if v is None:
        return ""
    if not isinstance(v, (str, int, float)):
        raise ConfigError(f"{field} must be text")
    v = str(v).strip()
    if len(v) > limit:
        raise ConfigError(f"{field} is too long")
    return v


def _clean_url(v):
    v = _clean_text(v, 300, "base_url").rstrip("/")
    if v and not re.match(r"^https?://[^\s/]+", v):
        raise ConfigError("base_url must start with http:// or https://")
    return v


def _clean_number(v, lo, hi, default):
    try:
        n = float(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def sanitize_integration(data, old=None):
    """Validate one integration from the web page and return a clean dict."""
    if not isinstance(data, dict):
        raise ConfigError("integration must be an object")
    old = old or {}
    data = _restore_secrets(data, old)
    kind = data.get("type", old.get("type"))
    if kind not in TYPES:
        raise ConfigError(f"type must be one of {', '.join(TYPES)}")
    out = {
        "type": kind,
        "name": _clean_text(data.get("name"), 60, "name") or kind.title(),
        "enabled": _bool(data.get("enabled")),
        "allow_control": _bool(data.get("allow_control")),
        "base_url": _clean_url(data.get("base_url")),
        "verify_tls": data.get("verify_tls", True) is not False,
        "timeout": _clean_number(data.get("timeout"), 1, 60, 8),
    }
    if kind == "jellyfin":
        out["api_key"] = _clean_text(data.get("api_key"), 200, "api_key")
        out["user"] = _clean_text(data.get("user"), 80, "user")
        return out

    auth = data.get("auth") or {}
    atype = auth.get("type", "none")
    if atype not in ("none", "bearer", "header", "basic"):
        raise ConfigError("auth type must be none, bearer, header or basic")
    out["auth"] = {
        "type": atype,
        "token": _clean_text(auth.get("token"), 500, "token"),
        "header_name": _clean_text(auth.get("header_name"), 80, "header_name"),
        "header_value": _clean_text(auth.get("header_value"), 500, "header_value"),
        "username": _clean_text(auth.get("username"), 120, "username"),
        "password": _clean_text(auth.get("password"), 200, "password"),
    }
    if atype == "header" and not re.match(r"^[A-Za-z0-9-]+$", out["auth"]["header_name"] or "x!"):
        raise ConfigError("header_name may only contain letters, digits and dashes")
    test_path = _clean_text(data.get("test_path"), 200, "test_path") or "/"
    if not test_path.startswith("/"):
        raise ConfigError("test_path must start with /")
    out["test_path"] = test_path

    actions, seen = [], set()
    for i, a in enumerate(data.get("actions") or []):
        if not isinstance(a, dict):
            raise ConfigError(f"action {i + 1} is invalid")
        name = _clean_text(a.get("name"), 41, "action name")
        if not ACTION_RE.match(name):
            raise ConfigError(f"action name {name!r}: use lowercase letters, digits and underscores")
        if name in seen:
            raise ConfigError(f"duplicate action name {name!r}")
        seen.add(name)
        method = str(a.get("method", "GET")).upper()
        if method not in METHODS:
            raise ConfigError(f"action {name}: method must be one of {', '.join(METHODS)}")
        path = _clean_text(a.get("path"), 300, "path")
        if not path.startswith("/"):
            raise ConfigError(f"action {name}: path must start with /")
        actions.append({
            "name": name,
            "description": _clean_text(a.get("description"), 300, "description") or name,
            "method": method,
            "path": path,
            "query": _clean_text(a.get("query"), 300, "query"),
            "body": _clean_text(a.get("body"), 4000, "body"),
            "confirm": _bool(a.get("confirm")),
        })
        if len(actions) > 50:
            raise ConfigError("at most 50 actions per integration")
    out["actions"] = actions
    return out


class ConfigStore:
    def __init__(self, path=None):
        self.path = Path(path or DEFAULT_PATH)
        self._lock = threading.RLock()
        self._data = self._load()

    # -- persistence -------------------------------------------------------
    def _load(self):
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text())
                if isinstance(data, dict):
                    data.setdefault("web", copy.deepcopy(DEFAULTS["web"]))
                    data.setdefault("integrations", {})
                    return data
            except (OSError, json.JSONDecodeError):
                pass
        return copy.deepcopy(DEFAULTS)

    def _write(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".integrations-")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(self._data, f, indent=2)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # -- reads -------------------------------------------------------------
    def snapshot(self):
        with self._lock:
            return copy.deepcopy(self._data)

    def masked(self):
        return _mask(self.snapshot())

    def web(self):
        return self.snapshot()["web"]

    def integration(self, iid):
        return self.snapshot()["integrations"].get(iid)

    # -- writes ------------------------------------------------------------
    def set_integration(self, iid, data):
        if not ID_RE.match(iid or ""):
            raise ConfigError("id: use lowercase letters, digits and underscores (max 32)")
        with self._lock:
            clean = sanitize_integration(data, self._data["integrations"].get(iid))
            self._data["integrations"][iid] = clean
            self._write()
            return copy.deepcopy(clean)

    def delete_integration(self, iid):
        with self._lock:
            if iid not in self._data["integrations"]:
                raise ConfigError("no such integration")
            del self._data["integrations"][iid]
            self._write()
