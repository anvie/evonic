"""Turn-local schema selection. Execution authorization belongs to the registry."""
from __future__ import annotations

# Only defer these first-party functions. Keep all other tools directly callable,
# including unknown extensions, workflow transitions, memory and media tools.
_SPECIALISTS = {
    "cleanup_attachments": "expire old uploads",
    "copy_status": "check a background portal transfer",
    "portal_copy": "copy between workspace and portals",
    "resolve_agent_approval": "resolve another agent's approval",
    "send_channel_message": "message an external channel",
}


class ToolExposure:
    """Select once per turn. Promotions append schemas, never change the catalog."""

    loader_name = "load_tool_schemas"

    def __init__(self, names, deferred, restored):
        self._core = names.difference(deferred, restored)
        self._order = sorted(self._core)
        self._deferred = deferred
        self._tail = list(dict.fromkeys(restored))
        catalog = ", ".join(f"{name} ({_SPECIALISTS[name]})" for name in sorted(deferred))
        self.loader = {"type": "function", "function": {
            "name": self.loader_name,
            "description": ("Call once to expose these tools for this turn, then call the needed "
                            f"tool directly. Performs no actions. Available: {catalog}."),
            # A compacted request may strip descriptions. The enum keeps
            # discovery possible there too. One load always exposes the set.
            "parameters": {"type": "object", "properties": {
                "tool": {"type": "string", "enum": sorted(deferred)},
            }},
        }}

    @classmethod
    def create(cls, tools, messages, *, required=None, protected=(), restored=()):
        # Small / constrained catalogs don't justify an extra discovery call.
        if not tools or len(tools) < 16 or cls.loader_name in protected:
            return None
        names = [(t.get("function") or {}).get("name") for t in tools]
        if (not all(isinstance(n, str) and n for n in names)
                or len(set(names)) != len(tools) or cls.loader_name in names):
            return None
        if isinstance(required, dict):
            required = (required.get("function") or {}).get("name") or required.get("name")
        names = set(names)
        deferred = names.intersection(_SPECIALISTS).difference(protected, restored)
        if len(deferred) < 3:
            return None
        policy = cls(names, deferred, restored)
        policy.observe(required)
        for msg in messages:
            policy.observe_message(msg)
        # A single remaining schema rarely repays the loader overhead.
        return policy if len(policy.pending) > 1 else None

    @property
    def pending(self):
        return self._deferred.difference(self._tail)

    def observe(self, name):
        if name in ("copy_status", "portal_copy"):
            wanted = ("portal_copy", "copy_status")
        elif name == "list_sessions":
            wanted = ("send_channel_message",)
        else:
            wanted = (name,)
        for item in wanted:
            if item in self._deferred and item not in self._tail:
                self._tail.append(item)

    def observe_message(self, msg):
        for call in msg.get("tool_calls") or ():
            self.observe((call.get("function") or {}).get("name"))
        if msg.get("role") not in ("user", "system"):
            return
        text = msg.get("content")
        if isinstance(text, list):
            text = "\n".join(p["text"] for p in text
                             if isinstance(p, dict) and isinstance(p.get("text"), str))
        if not isinstance(text, str):
            return
        if "/_portal/" in text:
            self.observe("portal_copy")
        if "approval_id" in text:
            self.observe("resolve_agent_approval")
        for name in sorted(self.pending):
            if name in text:
                self.observe(name)

    def load(self):
        for name in sorted(self.pending):
            self.observe(name)
        return {"loaded": sorted(self._deferred)}

    def view(self, tools):
        """Resolve against the current allowed definitions, never a cached schema."""
        current = {t["function"]["name"]: t for t in tools}
        if (self.loader_name in current or not self._deferred.issubset(current)
                or len(current) != len(tools)):
            return tools
        base = [current[name] for name in self._order if name in current]
        for name in current:
            if name not in self._core and name not in self._deferred and name not in self._tail:
                self._tail.append(name)
        return base + [self.loader] + [current[n] for n in self._tail if n in current]
