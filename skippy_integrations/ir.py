"""IR remotes: ESP32 blasters on your network that send infrared codes to TVs and other gear.

Each *transmitter* is an ESP32 running the firmware in firmware/esp32-ir (HTTP API with a
token). Each *device* ("living room tv") points at a transmitter and has named
*commands* (power, volume_up, hdmi_2 ...), each a learned or typed IR code.

Skippy's tools are built from this config, so the model sees your real device and command
names. Sending an IR command changes things, so the send tool only exists when
"Allow control" is on.
"""

import json
import re
import time
from difflib import SequenceMatcher

from .base import Integration, IntegrationError, Tool, http_request, parse_json

SEND_GAP = 0.15          # seconds between repeated sends ("volume up 5 times")
MAX_TIMES = 20
LEARN_SECONDS = 8
INVENTORY_LIMIT = 1400   # characters of device/command list put in the tool description


def _norm(text):
    return re.sub(r"[\s_-]+", " ", str(text).strip().lower())


def _best(wanted, names, floor):
    """Exact, then unique substring, then clearly-best fuzzy match. Returns a name or None."""
    w = _norm(wanted)
    by_norm = {_norm(n): n for n in names}
    if w in by_norm:
        return by_norm[w]
    hits = [n for k, n in by_norm.items() if w and (w in k or k in w)]
    if len(hits) == 1:
        return hits[0]
    if hits:                  # several names contain it ("tv", "volume"): ask, don't guess
        return None
    scored = sorted(((SequenceMatcher(None, w, _norm(n)).ratio(), n) for n in names), reverse=True)
    if scored and scored[0][0] >= floor and (len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.05):
        return scored[0][1]
    return None


class IRBlaster(Integration):
    # -- lookups -----------------------------------------------------------
    def _devices(self):
        return {d["name"]: d for d in self.cfg.get("devices", [])}

    def _transmitter(self, name):
        txs = {t["name"]: t for t in self.cfg.get("transmitters", [])}
        if not txs:
            raise IntegrationError("no IR transmitters are set up yet")
        if name:
            if name not in txs:
                raise IntegrationError(f"there is no transmitter called {name}")
            return txs[name]
        if len(txs) == 1:
            return next(iter(txs.values()))
        raise IntegrationError("this device has no transmitter chosen; pick one on the settings page")

    def _device(self, name):
        devices = self._devices()
        if not devices:
            raise IntegrationError("no IR devices are set up yet")
        if not name:
            if len(devices) == 1:
                return next(iter(devices.values()))
            raise IntegrationError("which device? Options: " + ", ".join(devices))
        match = _best(name, list(devices), 0.6)
        if not match:
            raise IntegrationError(f"no IR device matches {name!r}. Options: " + ", ".join(devices))
        return devices[match]

    @staticmethod
    def _command(device, name):
        cmds = {c["name"]: c for c in device.get("commands", [])}
        if not cmds:
            raise IntegrationError(f"{device['name']} has no commands yet")
        match = _best(name or "", list(cmds), 0.75)
        if not match:
            raise IntegrationError(f"{device['name']} has no command like {name!r}. Commands: " + ", ".join(cmds))
        return cmds[match]

    # -- talking to the ESP32 ---------------------------------------------
    @staticmethod
    def _headers(tx):
        h = {"Accept": "application/json", "Content-Type": "application/json"}
        if tx.get("token"):
            h["Authorization"] = f"Bearer {tx['token']}"
        return h

    @staticmethod
    def _payload(cmd):
        if cmd["protocol"] == "RAW":
            return {"protocol": "RAW", "raw": [int(x) for x in cmd["code"].split(",")],
                    "khz": cmd.get("khz", 38), "repeat": cmd.get("repeat", 0)}
        return {"protocol": cmd["protocol"], "code": cmd["code"],
                "bits": cmd.get("bits", 0), "repeat": cmd.get("repeat", 0)}

    def _send_once(self, tx, cmd):
        status, text = http_request("POST", tx["url"] + "/send", headers=self._headers(tx),
                                    body=json.dumps(self._payload(cmd)),
                                    timeout=self.timeout, verify=self.verify)
        reply = parse_json(text) if text.strip() else {}
        if isinstance(reply, dict) and reply.get("error"):
            raise IntegrationError(f"the transmitter said: {reply['error']}")

    # -- tools -------------------------------------------------------------
    def _send(self, a):
        device = self._device(a.get("device"))
        cmd = self._command(device, a.get("command"))
        tx = self._transmitter(device.get("transmitter"))
        times = max(1, min(int(a.get("times") or 1), MAX_TIMES))
        for i in range(times):
            if i:
                time.sleep(SEND_GAP)
            self._send_once(tx, cmd)
        suffix = f" {times} times" if times > 1 else ""
        return f"Sent {cmd['name'].replace('_', ' ')} to {device['name']}{suffix}."

    def _list(self, a):
        devices = self.cfg.get("devices", [])
        if not devices:
            return "No IR devices are set up yet."
        return "\n".join(f"{d['name']}: " + (", ".join(c["name"] for c in d["commands"]) or "no commands yet")
                         for d in devices)

    def tools(self):
        devices = self.cfg.get("devices", [])
        tools = [Tool(f"{self.id}_list", "List the IR-controlled devices (TVs and so on) and their commands.", self._list)]
        if not devices:
            return tools
        inventory = "; ".join(f"{d['name']}: {', '.join(c['name'] for c in d['commands']) or 'none'}" for d in devices)
        if len(inventory) > INVENTORY_LIMIT:
            inventory = inventory[:INVENTORY_LIMIT] + "…"
        tools.append(Tool(
            f"{self.id}_send",
            "Send an infrared remote-control command to a TV or other device, like pressing a button on its remote. "
            "Use the exact command name. For 'volume up a few times', use the times argument. "
            f"Devices and commands: {inventory}",
            self._send,
            {"device": {"type": "string", "enum": [d["name"] for d in devices],
                        "description": "Which device"},
             "command": {"type": "string", "description": "A command name from that device's list"},
             "times": {"type": "integer", "description": f"How many times to press it (default 1, max {MAX_TIMES})"}},
            ["device", "command"] if len(devices) > 1 else ["command"], control=True))
        return tools

    # -- used by the settings page ----------------------------------------
    def learn(self, transmitter):
        """Ask a transmitter to listen for a button press and report the code."""
        tx = self._transmitter(transmitter)
        status, text = http_request(
            "GET", tx["url"] + f"/learn?timeout={LEARN_SECONDS * 1000}", headers=self._headers(tx),
            timeout=max(self.timeout, LEARN_SECONDS + 5), verify=self.verify, raw_errors=True)
        try:
            data = parse_json(text)
        except IntegrationError:
            data = {}
        if status in (401, 403):
            raise IntegrationError("the transmitter refused the token; check it on the settings page")
        if not isinstance(data, dict):
            data = {}
        if status != 200 or data.get("error"):
            raise IntegrationError(str(data.get("error") or f"the transmitter didn't hear a signal (HTTP {status})"))
        proto = str(data.get("protocol", "")).upper()
        if proto == "RAW":
            raw = data.get("raw") or []
            if len(raw) < 2:
                raise IntegrationError("the signal was too short to learn; try again closer to the receiver")
            return {"protocol": "RAW", "code": ",".join(str(int(x)) for x in raw[:600]),
                    "bits": 0, "khz": int(data.get("khz", 38))}
        if not proto or not data.get("code"):
            raise IntegrationError("the transmitter sent back something I couldn't read")
        return {"protocol": proto, "code": str(data["code"]), "bits": int(data.get("bits", 0)), "khz": 38}

    def test(self):
        txs = self.cfg.get("transmitters", [])
        if not txs:
            raise IntegrationError("add at least one transmitter first")
        ok, bad = [], []
        for tx in txs:
            try:
                status, text = http_request("GET", tx["url"] + "/info", headers=self._headers(tx),
                                            timeout=self.timeout, verify=self.verify)
                info = parse_json(text)
                ok.append(f"{tx['name']} is up ({info.get('name', 'esp32')}, "
                          f"{'can' if info.get('receiver') else 'cannot'} learn codes)")
            except IntegrationError as e:
                bad.append(f"{tx['name']}: {e}")
        if not ok:
            raise IntegrationError("; ".join(bad))
        return "; ".join(ok) + (f". Problems: {'; '.join(bad)}" if bad else ".")
