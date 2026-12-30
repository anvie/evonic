"""Global, credential-scoped HTTPS authentication exceptions for Command Guard."""
import json
import logging
import re
import sqlite3
from urllib.parse import urlsplit

from backend.http_analysis import Analyzer

_NAME = r"[A-Z_][A-Z0-9_]{0,95}"
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = rf"{_LABEL}(?:\.{_LABEL})*"
_URL = rf"https://{_HOST}(?::[0-9]{{1,5}})?(?:/[A-Za-z0-9_./~-]*)?"
_COLUMNS = "id, origin, credential, enabled, created_by, created_at, updated_at, last_used_at, source_agent"


def normalize(value, glob=True):
    if not isinstance(value, str) or not value.isascii() or len(value) > 270:
        raise ValueError("Enter a valid HTTPS destination.")
    match = re.fullmatch(rf"(?:https://)?(\*\.)?({_HOST})(?::([0-9]{{1,5}}))?/?", value.lower())
    if not match:
        raise ValueError("Use a host or HTTPS origin without paths, query strings or credentials.")
    star, host, port = match.groups()
    if len(host) > 253 or (star and (not glob or "." not in host or host.split(".")[-1].isdigit())):
        raise ValueError("Use a leading wildcard such as *.example.com.")
    number = int(port or 443)
    if not 1 <= number <= 65535:
        raise ValueError("Invalid HTTPS port.")
    return "https://" + (star or "") + host + (f":{number}" if number != 443 else "")


def matches(pattern, origin):
    """Both inputs are canonical. The leading glob never includes the apex."""
    if pattern.startswith("https://*."):
        return origin.endswith(pattern[len("https://*"):])
    return pattern == origin


def list_rules(db):
    with db._connect() as conn:
        rows = conn.execute(f"SELECT {_COLUMNS} FROM trusted_destinations ORDER BY origin, credential")
        return [dict(zip(_COLUMNS.split(", "), row)) for row in rows]


def change(db, actor, data, rule_id=None, *, delete=False, approval=None):
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object.")
    if not delete:
        origin = normalize(data.get("origin"), glob=approval is None)
        key = data.get("credential")
        enabled = data.get("enabled", True)
        if not isinstance(key, str) or not re.fullmatch(_NAME, key) or type(enabled) is not bool:
            raise ValueError("Use an uppercase environment variable name and a boolean enabled value.")
    with db._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        action = "create"
        if rule_id is not None:
            old = conn.execute("SELECT origin, credential, enabled FROM trusted_destinations WHERE id=?", (rule_id,)).fetchone()
            if not old:
                raise LookupError("Destination no longer exists.")
            if delete:
                action = "delete"
                origin, key, enabled = old
                conn.execute("DELETE FROM trusted_destinations WHERE id=?", (rule_id,))
            else:
                action = "update"
                conn.execute("""UPDATE trusted_destinations SET origin=?, credential=?, enabled=?,
                    updated_at=CURRENT_TIMESTAMP, last_used_at=CASE WHEN origin=? AND credential=?
                    THEN last_used_at END WHERE id=?""", (origin, key, enabled, origin, key, rule_id))
        else:
            if approval:
                existing = conn.execute("SELECT id, enabled FROM trusted_destinations WHERE origin=? AND credential=?",
                                        (origin, key)).fetchone()
                if existing:
                    if existing[1]:
                        return existing[0]
                    raise ValueError("This rule is disabled. Re-enable it in Safety or approve once.")
            rule_id = conn.execute("""INSERT INTO trusted_destinations
                (origin, credential, enabled, created_by, source_agent) VALUES (?,?,?,?,?)""",
                (origin, key, enabled, actor, approval.agent_id if approval else None)).lastrowid
        conn.execute("""INSERT INTO trusted_destination_audit
            (rule_id, action, actor, origin, credential, enabled, approval_id, agent_id)
            VALUES (?,?,?,?,?,?,?,?)""", (rule_id, action, actor, origin, key, enabled,
            approval.approval_id if approval else None, approval.agent_id if approval else None))
        return rule_id


def trusted(candidate):
    """Check all pairs against one snapshot. Record use only for a complete match."""
    from models.db import db
    targets = candidate.get("targets") or [candidate]
    try:
        with db._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            used = set()
            for target in targets:
                rows = conn.execute("""SELECT id, origin FROM trusted_destinations
                    WHERE enabled=1 AND credential=? ORDER BY length(origin) DESC""", (target["credential"],))
                found = next((i for i, pattern in rows if matches(pattern, target["origin"])), None)
                if found is None:
                    return False
                used.add(found)
            conn.executemany("UPDATE trusted_destinations SET last_used_at=CURRENT_TIMESTAMP WHERE id=?",
                             [(i,) for i in used])
            return True
    except sqlite3.Error:
        logging.getLogger(__name__).exception("Unable to verify trusted destination")
    return False


# Match the entire invocation. Disable curl's startup file and exclude redirects,
# shell expansions outside the auth header, additional transfers and debug output.
_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
_CURL_START = re.compile(r"(?:/usr/bin/)?curl[ \t]+(?:-q|--disable)[ \t]+")
_CURL_OPTION = re.compile(
    rf'(?:(?:-[fsS]+|--silent|--fail|--show-error)'
    rf'|(?:-X[ \t]*|--request[ \t]+)(?P<method>{"|".join(_METHODS)})'
    rf'|(?:-H|--header)[ \t]+(?P<auth>"(?i:Authorization: *Bearer +|(?:PRIVATE-TOKEN|X-API-Key|API-Key|X-Auth-Token|X-Access-Token): *)'
    rf'\$(?P<key>{_NAME}|\{{{_NAME}\}})")'
    r"""|(?:-H|--header)[ \t]+(?P<quote>['"])(?i:Content-Type: *application/json)(?P=quote)"""
    r"""|(?:-d|--data|--data-raw|--json)[ \t]+'(?P<body>[^'\r\n]+)')"""
    r'[ \t]+'
)
_CURL_TARGET = re.compile(rf"""(['"]?)({_URL})\1""")


def _curl_auth(code):
    start = _CURL_START.match(code)
    if not start:
        return None
    auth_span = None
    pos = start.end()
    options = {}
    while option := _CURL_OPTION.match(code, pos):
        if option["auth"]:
            auth_span = option.span("auth")
        pos = option.end()
        for name, value in option.groupdict().items():
            if value is not None:
                if name in options:
                    return None
                options[name] = value
    target = _CURL_TARGET.fullmatch(code, pos)
    if not target or "key" not in options:
        return None
    method = options.get("method", "POST" if "body" in options else "GET")
    if "body" in options:
        if method == "GET" or not isinstance(json.loads(options["body"]), dict):
            return None
    return (target[2], options["key"].strip("{}"), method), auth_span


def _curl_chain(code):
    """Accept only complete, independently authenticated transfers joined by &&."""
    if not _CURL_START.match(code):
        return None
    parts = [code] if _curl_auth(code) else re.split(r"[ \t]+&&[ \t]+", code)
    if len(parts) > 32:
        return None
    targets, descriptions = [], []
    for part in parts:
        curl = _curl_auth(part)
        if not curl:
            return None
        (url, key, method), (start, end) = curl
        target = dict(origin=normalize(urlsplit(url).netloc, False), credential=key, method=method)
        if target not in targets:
            targets.append(target)
        descriptions.append(part[:start] + f'"Authentication header from environment variable ${key}"' + part[end:])
    return targets[0] if len(targets) == 1 else {"targets": targets}, " && ".join(descriptions)


def identify(code, tool):
    return inspect_request(code, tool)[0]


def inspect_request(code, tool):
    """Keep guarded execution code separate from public authorization metadata."""
    if not isinstance(code, str) or len(code) > 8192 or not code.isascii() or "\r" in code:
        return None, None
    try:
        code = code.strip(" \t\n")
        if tool == "bash":
            chain = _curl_chain(code)
            if chain:
                return chain[0], None
            script = re.fullmatch(r"(?:cd /[a-zA-Z0-9_./-]+ && )?python3 - <<'([A-Z_]+)'\n(.+)\n\1", code, re.S)
            if not script or script[1] in script[2].splitlines():
                return None, None
            code = script[2]
        elif tool != "python":
            return None, None
        return Analyzer(normalize, _METHODS).analyze(code, tool)
    except (SyntaxError, TypeError, LookupError, ValueError, RecursionError, OverflowError):
        return None, None


def model_command(command, tool):
    """Describe a verified curl header without emitting a secret-shaped assignment."""
    if tool == "bash" and len(command) <= 8192 and command.isascii():
        code = command.strip(" \t\n")
        try:
            chain = _curl_chain(code)
            if chain:
                return chain[1]
        except (ValueError, RecursionError):
            pass
    return command
