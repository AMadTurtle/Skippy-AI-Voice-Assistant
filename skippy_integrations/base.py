"""Shared pieces: tool definition, HTTP helper (stdlib only), integration base class."""

import base64
import json
import re
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable

MAX_RESULT_CHARS = 1800   # tool results go back into the LLM prompt; keep them short


class IntegrationError(Exception):
    """A problem worth telling the user about, in plain words."""


@dataclass
class Tool:
    name: str
    description: str
    handler: Callable[[dict], str]
    properties: dict = field(default_factory=dict)   # JSON-schema property map
    required: list = field(default_factory=list)
    control: bool = False        # changes something (hidden unless allow_control is on)
    confirm: str = ""            # if set, the user must say yes out loud first

    def spec(self):
        return {"type": "function", "function": {
            "name": self.name,
            "description": self.description,
            "parameters": {"type": "object", "properties": self.properties,
                           "required": self.required},
        }}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects, so API keys can't leak to another host."""
    def redirect_request(self, *args, **kwargs):
        return None


def http_request(method, url, *, headers=None, body=None, timeout=8, verify=True, raw_errors=False):
    """Return (status, text). Raises IntegrationError with a readable message.

    With raw_errors=True, HTTP error statuses (4xx/5xx, and unfollowed redirects) are
    returned as (status, text) so the caller can read the server's own error details.
    Network failures still raise.
    """
    handlers = [_NoRedirect()]
    if url.lower().startswith("https://") and not verify:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
    opener = urllib.request.build_opener(*handlers)
    data = body.encode() if isinstance(body, str) else body
    if data is None and method in ("POST", "PUT", "PATCH"):
        data = b""
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read(1_000_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        error_text = e.read(4000).decode("utf-8", "replace")
        if raw_errors:
            return e.code, error_text
        snippet = error_text[:300].strip()
        if 300 <= e.code < 400:
            raise IntegrationError(f"server redirected ({e.code}); check the base URL and http/https")
        if e.code in (401, 403):
            raise IntegrationError(f"access denied ({e.code}); check the API key or credentials")
        if e.code == 404:
            raise IntegrationError("not found (404); check the base URL or path")
        raise IntegrationError(f"server returned {e.code}: {snippet[:150]}")
    except urllib.error.URLError as e:
        raise IntegrationError(f"can't reach the server: {getattr(e, 'reason', e)}")
    except (TimeoutError, OSError) as e:
        raise IntegrationError(f"connection problem: {e}")


def parse_json(text):
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        raise IntegrationError("the server's reply wasn't valid JSON")


def shorten(text, limit=MAX_RESULT_CHARS):
    # Tidy spacing but keep one item per line, so lists of results stay readable.
    lines = (re.sub(r"\s+", " ", line).strip() for line in text.splitlines())
    text = "\n".join(line for line in lines if line)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def basic_auth(user, password):
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


class Integration:
    store = None      # set by the registry; lets an integration save things it obtains itself

    def __init__(self, iid, cfg):
        self.id = iid
        self.cfg = cfg
        self.name = cfg.get("name") or iid
        self.timeout = float(cfg.get("timeout", 8))
        self.verify = cfg.get("verify_tls", True) is not False
        self.base_url = (cfg.get("base_url") or "").rstrip("/")

    def tools(self):
        return []

    def test(self):
        raise NotImplementedError
