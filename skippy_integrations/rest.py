"""Generic REST app connector, for apps like NetHub that have an HTTP API.

You describe each thing Skippy may do as an "action" on the settings page:

    name         lookup_device
    description  Find a device by name
    method       GET
    path         /api/devices/{name}
    query        verbose={verbose}                 (optional)
    body         {"room": "{room}"}                (optional, JSON text)

Anything in {curly_braces} becomes a parameter the assistant fills in from what you said.
Values are URL-encoded in paths and queries and JSON-escaped in bodies, so they can't
change which server or endpoint is called. Non-GET actions are "control" actions: they
only exist when "Allow control" is on, and can additionally require a spoken yes.
"""

import json
import re
from urllib.parse import quote, quote_plus

from .base import (Integration, IntegrationError, Tool, basic_auth, http_request, shorten)

PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9_]*)\}")


def _fill(template, values, encode):
    return PLACEHOLDER.sub(lambda m: encode(str(values[m.group(1)])), template)


def _path_encode(value):
    if value in ("", ".", ".."):
        raise IntegrationError("that value isn't allowed in a URL path")
    return quote(value, safe="")


def _json_encode(value):
    return json.dumps(value)[1:-1]


class RestApp(Integration):
    def _headers(self):
        auth = self.cfg.get("auth") or {}
        kind, h = auth.get("type", "none"), {"Accept": "application/json"}
        if kind == "bearer" and auth.get("token"):
            h["Authorization"] = f"Bearer {auth['token']}"
        elif kind == "header" and auth.get("header_name"):
            h[auth["header_name"]] = auth.get("header_value", "")
        elif kind == "basic":
            h["Authorization"] = basic_auth(auth.get("username", ""), auth.get("password", ""))
        return h

    def _run(self, action, values):
        if not self.base_url:
            raise IntegrationError(f"{self.name} has no base URL yet")
        missing = [n for n in self._params(action) if not str(values.get(n, "")).strip()]
        if missing:
            raise IntegrationError("missing: " + ", ".join(missing))
        url = self.base_url + _fill(action["path"], values, _path_encode)
        if action.get("query"):
            url += "?" + _fill(action["query"], values, quote_plus)
        headers, body = self._headers(), None
        if action.get("body"):
            body = _fill(action["body"], values, _json_encode)
            headers["Content-Type"] = "application/json"
        status, text = http_request(action["method"], url, headers=headers, body=body,
                                    timeout=self.timeout, verify=self.verify)
        try:
            text = json.dumps(json.loads(text), separators=(",", ":"))
        except (json.JSONDecodeError, TypeError):
            pass
        return f"OK ({status}). " + shorten(text) if text.strip() else f"OK ({status})."

    @staticmethod
    def _params(action):
        names = []
        for part in (action["path"], action.get("query", ""), action.get("body", "")):
            for n in PLACEHOLDER.findall(part):
                if n not in names:
                    names.append(n)
        return names

    def tools(self):
        tools = []
        for a in self.cfg.get("actions", []):
            params = self._params(a)
            control = a["method"] != "GET"
            tools.append(Tool(
                f"{self.id}_{a['name']}",
                f"{self.name}: {a['description']}",
                (lambda vals, a=a: self._run(a, vals)),
                {n: {"type": "string", "description": f"Value for {n}"} for n in params},
                params, control=control or a.get("confirm", False),
                confirm=(f"{a['description']}. Say yes to go ahead." if a.get("confirm") else ""),
            ))
        return tools

    def test(self):
        path = self.cfg.get("test_path") or "/"
        status, text = http_request("GET", self.base_url + path, headers=self._headers(),
                                    timeout=self.timeout, verify=self.verify)
        return f"Reached {self.base_url}{path} (HTTP {status}): " + shorten(text, 120)
