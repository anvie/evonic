"""MCP settings shared by the tool runtime and the settings API."""

import json
import math
from decimal import Decimal
from typing import Optional
from urllib.parse import urlsplit

MASK = "********"
TIMEOUTS = ("CALL_TIMEOUT_SECONDS", "STARTUP_TIMEOUT_SECONDS")


class MCPError(Exception):
    """Raised for any MCP transport, protocol, or configuration failure."""

    def __init__(self, message: str, code: Optional[int] = None):
        super().__init__(message)
        self.message = message
        self.code = code


def parse_servers(raw, *, strict=False):
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError as e:
        raise MCPError(f"MCP_SERVERS config is not valid JSON: {e}")
    if not isinstance(parsed, dict):
        raise MCPError(
            "MCP_SERVERS must be a JSON object mapping server name to "
            "{command, args, env, cwd, enabled} or {url, headers, enabled}")

    servers = {}
    for name, cfg in parsed.items():
        if not isinstance(cfg, dict):
            raise MCPError(f"MCP server '{name}': config must be a JSON object")
        if strict:
            if not name.strip() or name != name.strip():
                raise MCPError("Server names must be nonempty without surrounding spaces")
            if not isinstance(cfg.get("enabled", True), bool):
                raise MCPError(f"Server '{name}' requires a boolean enabled value")
            if cfg.get("cwd") is not None and not isinstance(cfg["cwd"], str):
                raise MCPError(f"Server '{name}' requires a string or null cwd")
            for field, expected in (("headers", dict), ("env", dict), ("args", list)):
                if field in cfg and not isinstance(cfg[field], expected):
                    raise MCPError(f"Server '{name}' has invalid {field}")
        url = cfg.get("url")
        if url is not None:
            if cfg.get("command") is not None:
                raise MCPError(
                    f"MCP server '{name}': give either 'command' (stdio) or 'url' (HTTP), not both")
            if not isinstance(url, str) or not url.strip().startswith(("http://", "https://")):
                raise MCPError(f"MCP server '{name}': 'url' must be an http(s) URL")
            if strict:
                try:
                    parts = urlsplit(url.strip())
                    if not parts.hostname or parts.port == 0 or any(c.isspace() for c in url.strip()):
                        raise ValueError
                except ValueError:
                    raise MCPError(f"Invalid URL for server '{name}'")
            headers = cfg.get("headers") or {}
            if not isinstance(headers, dict):
                raise MCPError(f"MCP server '{name}': 'headers' must be an object")
            servers[str(name)] = {
                "url": url.strip(),
                "headers": {str(k): str(v) for k, v in headers.items()},
                "enabled": bool(cfg.get("enabled", True)),
            }
            continue
        command = cfg.get("command")
        if not isinstance(command, str) or not command.strip():
            raise MCPError(f"MCP server '{name}': 'command' (string) or 'url' is required")
        args = cfg.get("args") or []
        env = cfg.get("env") or {}
        if not isinstance(args, list) or not isinstance(env, dict):
            raise MCPError(
                f"MCP server '{name}': 'args' must be a list and 'env' an object")
        servers[str(name)] = {
            "command": command.strip(),
            "args": args,
            "env": env,
            "cwd": cfg.get("cwd") or None,
            "enabled": bool(cfg.get("enabled", True)),
        }
    return servers


def resolve_settings(global_cfg, local):
    mode = local.get("CONFIG_MODE", "global")
    if mode not in ("global", "custom", "merge"):
        raise MCPError("Invalid MCP configuration mode")
    servers = {} if mode == "custom" else parse_servers(global_cfg.get("MCP_SERVERS"))
    timeouts = []
    for key, default in zip(TIMEOUTS, (120, 60)):
        value = local.get(key, "") if mode != "global" else ""
        inherited = value == ""
        try:
            number = float(global_cfg.get(key, default) if inherited else value)
            if not math.isfinite(number) or number <= 0 or isinstance(value, bool):
                raise ValueError
        except (ValueError, TypeError, OverflowError):
            if not inherited:
                raise MCPError(f"{key} must be a positive number or blank")
            number = default
        timeouts.append(number)
    if mode != "global":
        raw = local.get("MCP_SERVERS", "{}")
        if not isinstance(raw, str) or not raw.strip():
            raise MCPError("Enter a JSON object. Use {} for no servers.")
        servers.update(parse_servers(raw, strict=True))
    return servers, tuple(timeouts)


def public_servers(raw):
    """Hide credential-bearing values, including tokens in URLs and command arguments."""
    if not raw:
        return ""
    try:
        entries = json.loads(raw)
        for cfg in entries.values():
            for key in cfg:
                if key in ("headers", "env"):
                    cfg[key] = {k: MASK for k in cfg[key]} if cfg[key] else cfg[key]
                elif key == "args" and cfg[key]:
                    cfg[key] = [MASK for _ in cfg[key]]
                elif key not in ("command", "enabled", "cwd", "args") and cfg[key] is not None:
                    cfg[key] = MASK
        return json.dumps(entries, indent=2, ensure_ascii=False)
    except (ValueError, TypeError, AttributeError):
        return ""  # Never echo an unparseable stored secret.


def restore_servers(raw, previous):
    """Resolve masks only at the same server and field path in the same scope."""
    if not isinstance(raw, str):
        raise MCPError("MCP_SERVERS must be a JSON string")
    if not raw.strip():
        return raw
    try:
        old = json.loads(previous)
    except (TypeError, ValueError):
        old = {}

    def restore(value, prior):
        if value == MASK:
            if prior is None:
                raise MCPError("Re-enter masked values for new or renamed fields")
            return prior
        if isinstance(value, dict):
            return {k: restore(v, prior.get(k) if isinstance(prior, dict) else None)
                    for k, v in value.items()}
        if isinstance(value, list):
            return [restore(v, prior[i] if isinstance(prior, list) and i < len(prior) else None)
                    for i, v in enumerate(value)]
        return value

    try:
        entries = restore(json.loads(raw), old)
    except ValueError as e:
        raise MCPError(f"Invalid MCP_SERVERS JSON: {e}")
    restored = json.dumps(entries, ensure_ascii=False)
    parse_servers(restored)
    return restored


def prepare_settings(values, previous, global_cfg):
    """Validate the entire proposed form before committing any field."""
    if not isinstance(values, dict) or not values or values.keys() - previous.keys():
        raise MCPError("Expected MCP settings as a JSON object with known fields")
    candidate = {**previous, **values}
    if "MCP_SERVERS" in values:
        candidate["MCP_SERVERS"] = restore_servers(values["MCP_SERVERS"], previous["MCP_SERVERS"])
    if values == {"CONFIG_MODE": "global"}:
        # Allow recovery even when an old custom configuration is malformed.
        resolve_settings(global_cfg, candidate)
        return {"CONFIG_MODE": "global"}
    if candidate["CONFIG_MODE"] == "global":
        resolve_settings(global_cfg, {**candidate, "CONFIG_MODE": "custom"})
    resolve_settings(global_cfg, candidate)
    for key in TIMEOUTS:
        if key in values and candidate[key] != "":
            # The existing number reader recognizes decimal notation.
            candidate[key] = format(Decimal(str(float(candidate[key]))), "f")
    return {key: candidate[key] for key in values}
