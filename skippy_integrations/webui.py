"""Settings web page for integrations (stdlib only, runs inside the assistant process).

Safe defaults, because this page can hold API keys and switch on device control:
  * Binds to 127.0.0.1 only. To reach it from another machine, set web.host in the
    config AND set web.token; without a token the server refuses to start on a
    non-loopback address.
  * API calls from a browser must send a custom header and a same-site Origin, and the
    Host header must be a loopback name when bound to loopback (blocks CSRF and DNS
    rebinding from other websites you have open).
  * Secrets are masked in everything sent to the browser.
"""

import hmac
import html
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import spotify
from .base import IntegrationError
from .registry import Registry
from .store import ConfigError

INDEX = Path(__file__).with_name("webui.html")
LOOPBACK = {"127.0.0.1", "localhost", "[::1]", "::1"}
MAX_BODY = 256 * 1024


def _host_only(host_header):
    h = (host_header or "").strip().lower()
    if h.startswith("["):
        return h.split("]")[0] + "]"
    return h.rsplit(":", 1)[0] if ":" in h else h


def make_handler(store, registry):
    class Handler(BaseHTTPRequestHandler):
        server_version = "SkippyUI"

        def log_message(self, *args):          # keep the voice console quiet
            pass

        # -- helpers -------------------------------------------------------
        def _send(self, code, payload, ctype="application/json"):
            body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                             "script-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def _err(self, code, msg):
            self._send(code, {"error": msg})

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                raise ConfigError("request too large")
            try:
                return json.loads(self.rfile.read(n) or b"{}")
            except json.JSONDecodeError:
                raise ConfigError("request wasn't valid JSON")

        def _allowed(self, api):
            web = store.web()
            bound_loopback = web.get("host", "127.0.0.1") in LOOPBACK
            if bound_loopback and _host_only(self.headers.get("Host")) not in LOOPBACK:
                self._err(403, "bad Host header")
                return False
            if not api:
                return True
            if self.command != "GET":
                origin = self.headers.get("Origin")
                if self.headers.get("X-Skippy") != "1":
                    self._err(403, "missing X-Skippy header")
                    return False
                if origin and urlparse(origin).netloc.lower() != (self.headers.get("Host") or "").lower():
                    self._err(403, "cross-site request blocked")
                    return False
            token = web.get("token") or ""
            if token:
                sent = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
                if not hmac.compare_digest(sent.encode(), token.encode()):
                    self._err(401, "token required")
                    return False
            return True

        # -- routing -------------------------------------------------------
        def do_GET(self):
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                if self._allowed(api=False):
                    self._send(200, INDEX.read_bytes(), "text/html; charset=utf-8")
            elif path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
            elif path == "/api/config":
                if self._allowed(api=True):
                    cfg = store.masked()
                    for iid, c in cfg["integrations"].items():
                        c["tools"] = registry.describe(iid)
                    web = cfg["web"]
                    self._send(200, {"web": {"host": web["host"], "port": web["port"],
                                             "token_set": bool(store.web().get("token")),
                                             "redirect_uri": self._redirect_uri()},
                                     "integrations": cfg["integrations"]})
            elif path == "/api/spotify/login":
                if self._allowed(api=True):
                    iid = parse_qs(urlparse(self.path).query).get("id", ["spotify"])[0]
                    self._guard(lambda: self._send(200, {
                        "url": spotify.begin_login(store, iid, self._redirect_uri()),
                        "redirect_uri": self._redirect_uri()}))
            elif path == "/spotify/callback":
                # Spotify sends the browser here. It can't carry our token, so the secret
                # one-time "state" value created by the login step is what authorizes it.
                if self._allowed(api=False):
                    self._spotify_callback()
            else:
                self._err(404, "not found")

        def do_PUT(self):
            parts = urlparse(self.path).path.strip("/").split("/")
            if parts[:2] == ["api", "integrations"] and len(parts) == 3 and self._allowed(True):
                self._guard(lambda: self._send(200, {"ok": True, "integration": _public(
                    store.set_integration(parts[2], self._body()), registry, parts[2])}))
            else:
                self._err(404, "not found")

        def do_DELETE(self):
            parts = urlparse(self.path).path.strip("/").split("/")
            if parts[:2] == ["api", "integrations"] and len(parts) == 3 and self._allowed(True):
                self._guard(lambda: (store.delete_integration(parts[2]), self._send(200, {"ok": True})))
            else:
                self._err(404, "not found")

        def do_POST(self):
            parts = urlparse(self.path).path.strip("/").split("/")
            if not self._allowed(True):
                return
            if parts[:2] == ["api", "integrations"] and len(parts) == 4 and parts[3] == "test":
                self._guard(lambda: self._test(parts[2]))
            elif parts == ["api", "tools", "call"]:
                self._guard(self._call_tool)
            elif parts == ["api", "ir", "learn"]:
                self._guard(self._learn)
            else:
                self._err(404, "not found")

        def _redirect_uri(self):
            # Spotify only accepts a loopback IP (not "localhost") for plain-http redirects.
            return f"http://127.0.0.1:{self.server.server_address[1]}/spotify/callback"

        def _spotify_callback(self):
            q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            ok = False
            if q.get("error"):
                msg = f"Spotify said: {q['error']}. Nothing was changed."
            else:
                try:
                    spotify.finish_login(store, q.get("state", ""), q.get("code", ""))
                    ok, msg = True, "Spotify is connected."
                except IntegrationError as e:
                    msg = str(e)
            page = ("<!doctype html><meta charset=utf-8><title>Spotify</title>"
                    + ("<meta http-equiv=refresh content='2;url=/'>" if ok else "")
                    + "<body style='font:16px system-ui;margin:3em;max-width:36em'>"
                    + f"<h2>{'Connected' if ok else 'Could not connect'}</h2>"
                    + f"<p>{html.escape(msg)}</p><p><a href='/'>Back to Skippy settings</a></p>")
            self._send(200 if ok else 400, page.encode(), "text/html; charset=utf-8")

        def _learn(self):
            body = self._body()
            integ = registry.get(str(body.get("integration", "ir")))
            if not integ or not hasattr(integ, "learn"):
                raise ConfigError("that integration can't learn IR codes")
            try:
                self._send(200, {"ok": True, "result": integ.learn(str(body.get("transmitter", "")))})
            except IntegrationError as e:
                self._send(200, {"ok": False, "message": str(e)})

        def _test(self, iid):
            integ = registry.get(iid)
            if not integ:
                raise ConfigError("no such integration")
            try:
                self._send(200, {"ok": True, "message": integ.test()})
            except IntegrationError as e:
                self._send(200, {"ok": False, "message": str(e)})

        def _call_tool(self):
            body = self._body()
            tools = registry.tools()
            name = body.get("name", "")
            if name not in tools:
                raise ConfigError("tool not available (is the integration enabled, and control allowed?)")
            # You are at the page and clicked Run, so no spoken confirmation is needed.
            self._send(200, {"result": registry.call(name, body.get("args") or {}, skip_confirm=True)})

        def _guard(self, fn):
            try:
                fn()
            except (ConfigError, IntegrationError) as e:
                self._err(400, str(e))
            except Exception as e:                       # noqa: BLE001
                self._err(500, f"{type(e).__name__}: {e}")

    return Handler


def _public(integration, registry, iid):
    from .store import _mask
    out = _mask(integration)
    out["tools"] = registry.describe(iid)
    return out


class _QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):   # client hung up mid-request: not news
        pass


def start_web_ui(store, registry=None):
    """Start the settings page in a background thread. Returns the URL, or None."""
    registry = registry or Registry(store)
    web = store.web()
    host, port, token = web.get("host", "127.0.0.1"), int(web.get("port", 8765)), web.get("token", "")
    if host not in LOOPBACK and not token:
        print(f"[web] NOT starting the settings page: it is set to listen on {host} "
              "but no web.token is configured. Set a token in the config file first.")
        return None
    try:
        server = _QuietServer((host, port), make_handler(store, registry))
    except OSError as e:
        print(f"[web] settings page couldn't start on {host}:{port}: {e}")
        return None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    shown = "localhost" if host in LOOPBACK else host
    return f"http://{shown}:{server.server_address[1]}/"
