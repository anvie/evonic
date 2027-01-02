"""secret_redaction — shared credential detection and redaction.

Single source of truth for the credential patterns used by:

* safety telemetry command previews (``decim_safety_telemetry.command_preview``), and
* tool-output redaction in the agent loop (``llm_loop`` serializes every tool
  result through ``redact_obj`` before it reaches the LLM, DB, chatlog, or UI).

Keeping one pattern set here guarantees the two consumers can never diverge.

Usage:
    from backend.services.secret_redaction import redact_text, redact_obj

    redact_text('DO_POSTGRES_PASSWORD: "s3cret"')   # -> 'DO_POSTGRES_PASSWORD: "[REDACTED]"'
    redact_obj({"stdout": "...", "nested": ["..."]})  # recursive, strings only
"""

from __future__ import annotations

import re
from typing import Any

REDACTED = "[REDACTED]"

# Credential-bearing key names.  A shell environment variable carries an
# arbitrary identifier prefix/suffix (``PGPASSWORD``, ``MYSQL_PWD``,
# ``NPM_TOKEN``, ``DOCKER_PASSWORD``, ``AWS_SECRET_ACCESS_KEY``), so anchoring
# the keyword with ``\b`` misses every one of them: the boundary sits before
# ``PG``, not before ``PASSWORD``.  Allow identifier characters on both sides.
_KEY_NAME = (
    r"(?:pass(?:word|wd|phrase)?|pwd|secret|token|api[_-]?key|access[_-]?key|credential"
    r"|private[_-]?key|session[_-]?id|x-amz-signature|x-goog-signature)"
)
# Consume escaped delimiters, multiline values and truncated quoted output.
_QUOTED_VALUE = (
    r'"(?:[^"\\]|\\[\s\S])*(?:"|\\?\Z)'
    r"|'(?:[^'\\]|\\[\s\S])*(?:'|\\?\Z)"
    r"|`(?:[^`\\]|\\[\s\S])*(?:`|\\?\Z)"
)
_VALUE = rf"({_QUOTED_VALUE}|(?:(?:bearer|basic)[ \t]+)?[^\s;&|]+)"
_KEY_ASSIGNMENT = (
    r"(?im)(?<![A-Za-z0-9])([A-Za-z0-9_.-]*" + _KEY_NAME + r"[A-Za-z0-9_.-]*)"
    r"(\s*[:=]\s*)" + _VALUE
)


def _quoted(value: str) -> bool:
    """True when *value* is wrapped in matching quote/backtick delimiters."""
    return len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'`"


def _redact_assignment(m: "re.Match[str]") -> str:
    """Replace an assignment value, preserving its quote delimiters."""
    key, sep, val = m.group(1), m.group(2), m.group(3)
    if _quoted(val):
        return key + sep + val[0] + REDACTED + val[0]
    return key + sep + REDACTED


def _redact_flag(m: "re.Match[str]") -> str:
    """Replace a --flag value, preserving its quote delimiters."""
    flag, val = m.group(1), m.group(2)
    if _quoted(val):
        return flag + val[0] + REDACTED + val[0]
    return flag + REDACTED


_ASSIGNMENT_PATTERN = re.compile(_KEY_ASSIGNMENT)
# stdout can contain just a slice of a JSON document. Match string fields
# without parsing the whole document or stopping at an escaped quote.
_QUOTED_FIELD = re.compile(
    r"""(?P<label>(?P<quote>["'])(?P<key>[A-Za-z0-9_.-]+)(?P=quote)\s*[:=]\s*)"""
    rf"(?P<value>{_QUOTED_VALUE})", re.M,
)
# Run before assignments so a YAML field or a shell variable cannot swallow
# the BEGIN marker and leave the body of a private key exposed.
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S
)
_HEADER_NAME = r"(?:(?:proxy-)?authorization|(?:set-)?cookie)"
_HEADER_LINE = re.compile(rf"(?im)^([ \t]*{_HEADER_NAME}[ \t]*:[ \t]*).+$")
_HEADERS = re.compile(rf"""(?i)\b({_HEADER_NAME}[ \t]*[:=][ \t]*)({_QUOTED_VALUE}|[^"'\r\n]+)""")
_SECRET_PATTERNS = [
    # Long options, mysql -p and curl's HTTP basic authentication.
    (re.compile(r"(?im)(--[a-z0-9_-]*" + _KEY_NAME + r"[a-z0-9_-]*(?:=|[ \t]+))"
                + _VALUE), _redact_flag),
    (re.compile(r"(?m)(\bmysql\b[^\n]*?\s-p)" + _VALUE), _redact_flag),
    (re.compile(r"(?m)(\bcurl\b[^\n]*?\s(?:-u[ \t]*|--user[= \t]+))" + _VALUE),
     _redact_flag),
    # Authorization: Bearer xyz / Bearer xyz
    (re.compile(r"(?i)\b(authorization\s*:\s*)?(bearer|basic|token)\s+[A-Za-z0-9._~+/=\-]{8,}"),
     lambda m: (m.group(1) or "") + m.group(2) + " " + REDACTED),
    # URL userinfo can omit either the username (Redis) or the password.
    (re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)([^\s:/@?#]*:)?[^\s/?#]+@"),
     r"\1\2" + REDACTED + "@"),
    # JWTs
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{4,}\b"), REDACTED),
    # Provider / cloud token prefixes (longest first so sk-ant- wins over sk-)
    (re.compile(r"\bxkeysib-[A-Za-z0-9_-]{16,}"), REDACTED),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{16,}"), REDACTED),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"), REDACTED),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), REDACTED),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}"), REDACTED),
    (re.compile(r"\b(?:github_pat_|glpat-|npm_|(?:sk|rk)_(?:live|test)_)[A-Za-z0-9_-]{16,}"), REDACTED),
    (re.compile(r"\bAIza[A-Za-z0-9_-]{35}"), REDACTED),
    (re.compile(r"\bSG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}"), REDACTED),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), REDACTED),
]

# Depth cap for redact_obj recursion: tool results are shallow JSON; the cap
# only exists to bound pathological nesting.
_MAX_DEPTH = 64

# A dict key whose name is (or contains, as a delimited segment) a credential
# keyword: ``password``, ``auth_token``, ``client_secret``, ``api_key``, ...
# The keyword must sit on a non-alphanumeric boundary so ``tokenizer`` or
# ``bypass`` do not trigger a false positive.
_SECRET_KEY_RE = re.compile(
    r"(?i)(?:^|[^a-z0-9])(?:" + _KEY_NAME + r")(?:[^a-z0-9]|$)"
)


_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _is_secret_key(key: str) -> bool:
    if key.lower() in {"authorization", "proxy-authorization", "cookie", "set-cookie", "pgpassword"}:
        return True
    return _SECRET_KEY_RE.search(_CAMEL_BOUNDARY.sub("_", key)) is not None


def _redact_quoted_field(m: re.Match[str]) -> str:
    if not _is_secret_key(m["key"]):
        return m[0]
    quote = m["value"][0]
    return m["label"] + quote + REDACTED + quote


def redact_text(text: str) -> str:
    """Apply every credential pattern.  Idempotent."""
    text = _PRIVATE_KEY.sub("[REDACTED PRIVATE KEY]", text)
    text = _QUOTED_FIELD.sub(_redact_quoted_field, text)
    text = _HEADER_LINE.sub(r"\1" + REDACTED, text)
    text = _HEADERS.sub(r"\1" + REDACTED, text)
    return redact_credential_literals(_ASSIGNMENT_PATTERN.sub(_redact_assignment, text))


def redact_credential_literals(text: str) -> str:
    """Mask flags, headers, URLs, private keys and tokens after assignment handling."""
    text = _PRIVATE_KEY.sub("[REDACTED PRIVATE KEY]", text)
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    return text


# Backwards-compatible private alias (decim_safety_telemetry._redact).
_redact = redact_text


def redact_obj(obj: Any, _depth: int = 0) -> Any:
    """Recursively redact credential-shaped strings inside a tool result.

    Two rules apply to ``str`` values:

    * a value under a credential-shaped dict key (``password``, ``auth_token``,
      ``client_secret``, ...) is replaced wholesale — structured JSON output
      often carries the secret as a bare value with no ``key=value`` context;
    * otherwise the value is scanned by :func:`redact_text` for assignment /
      flag / URL / PEM / JWT / token-prefix shapes.

    Non-string values pass through unchanged; containers are rebuilt so
    callers never mutate the original in place.
    """
    if _depth > _MAX_DEPTH:
        # Never forward an unscanned subtree (including cycles) to the caller.
        return REDACTED
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, dict):
        return {
            k: (REDACTED if isinstance(v, str) and _is_secret_key(str(k))
                else redact_obj(v, _depth + 1))
            for k, v in obj.items()
        }
    if isinstance(obj, tuple):
        return tuple(redact_obj(v, _depth + 1) for v in obj)
    if isinstance(obj, list):
        return [redact_obj(v, _depth + 1) for v in obj]
    return obj
