"""Turns the saved config into live tools the LLM can call."""

from .base import IntegrationError, Tool, shorten
from .ir import IRBlaster
from .jellyfin import Jellyfin
from .rest import RestApp
from .spotify import Spotify

KINDS = {"jellyfin": Jellyfin, "rest": RestApp, "spotify": Spotify, "ir": IRBlaster}


class Registry:
    """Rebuilt from the config on every call, so edits on the settings page apply instantly."""

    def __init__(self, store):
        self.store = store

    def _integrations(self, only_enabled=True):
        out = {}
        for iid, cfg in self.store.snapshot()["integrations"].items():
            cls = KINDS.get(cfg.get("type"))
            if cls and (cfg.get("enabled") or not only_enabled):
                out[iid] = cls(iid, cfg)
                out[iid].store = self.store
        return out

    def get(self, iid):
        return self._integrations(only_enabled=False).get(iid)

    def tools(self):
        tools = {}
        for iid, integ in self._integrations().items():
            allow = bool(integ.cfg.get("allow_control"))
            for t in integ.tools():
                if t.control and not allow:
                    continue
                tools[t.name] = t
        return tools

    def describe(self, iid):
        """All tools an integration could expose, and whether each is currently available."""
        integ = self.get(iid)
        if not integ:
            return []
        on = bool(integ.cfg.get("enabled"))
        allow = bool(integ.cfg.get("allow_control"))
        return [{"name": t.name, "description": t.description, "control": t.control,
                 "confirm": bool(t.confirm), "available": on and (allow or not t.control)}
                for t in integ.tools()]

    def ollama_specs(self):
        return [t.spec() for t in self.tools().values()]

    def call(self, name, args, confirm=None, skip_confirm=False):
        """Run a tool. Always returns text (errors included), never raises."""
        tool = self.tools().get(name)
        if not tool:
            return f"Error: there is no tool called {name}."
        args = {k: v for k, v in (args or {}).items() if k in tool.properties}
        missing = [r for r in tool.required if str(args.get(r, "")).strip() == ""]
        if missing:
            return "Error: missing " + ", ".join(missing)
        if tool.confirm and not skip_confirm:
            if not (confirm and confirm(tool.confirm)):
                return "Cancelled: the user did not confirm, so nothing was done."
        try:
            return shorten(str(tool.handler(args)))
        except IntegrationError as e:
            return f"Error: {e}"
        except (KeyError, ValueError, TypeError) as e:
            return f"Error: bad arguments ({e})"
        except Exception as e:                      # never crash the voice loop
            return f"Error: {type(e).__name__}: {e}"
