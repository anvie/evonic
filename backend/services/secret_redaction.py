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
    r"(?:pass(?:word|wd|phrase)?|pwd|secret|token|api[_-]?key|apikey|access[_-]?key|credential)"
)
_KEY_ASSIGNMENT = (
    r"(?i)(?<![A-Za-z0-9])([A-Za-z0-9_.-]*" + _KEY_NAME + r"[A-Za-z0-9_.-]*)"
    r"(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|`[^`]*`|[^\s;&|]+)"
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
_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # --password value / --password=value / --npm-token value / --api-key=value
    (re.compile(
        r"(?i)(--[a-z0-9-]*(?:pass(?:word|wd)?|token|api[-_]?key|secret)[a-z0-9-]*(?:=|\s+))"
        r"(\"[^\"]*\"|'[^']*'|[^\s]+)"),
     _redact_flag),
    # mysql style -pSECRET (no space)
    (re.compile(r"(?i)(\bmysql\b[^\n]*?\s-p)([^\s]+)"), r"\1" + REDACTED),
    # Authorization: Bearer xyz / Bearer xyz
    (re.compile(r"(?i)\b(authorization\s*:\s*)?(bearer|basic|token)\s+[A-Za-z0-9._~+/=\-]{8,}"),
     lambda m: (m.group(1) or "") + m.group(2) + " " + REDACTED),
    # PEM private key blocks
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
     "[REDACTED PRIVATE KEY]"),
    # scheme://user:pass@host
    (re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)([^\s:/@]+):([^\s@/]+)@"), r"\1\2:" + REDACTED + "@"),
    # JWTs
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{4,}\b"), REDACTED),
    # Provider / cloud token prefixes (longest first so sk-ant- wins over sk-)
    (re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{16,}"), REDACTED),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"), REDACTED),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), REDACTED),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}"), REDACTED),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), REDACTED),
]

# Depth cap for redact_obj recursion: tool results are shallow JSON; the cap
# only exists to bound pathological nesting.
_MAX_DEPTH = 8

# A dict key whose name is (or contains, as a delimited segment) a credential
# keyword: ``password``, ``auth_token``, ``client_secret``, ``api_key``, ...
# The keyword must sit on a non-alphanumeric boundary so ``tokenizer`` or
# ``bypass`` do not trigger a false positive.
_SECRET_KEY_RE = re.compile(
    r"(?i)(?:^|[^a-z0-9])(?:" + _KEY_NAME + r")(?:[^a-z0-9]|$)"
)


def _is_secret_key(key: str) -> bool:
    return _SECRET_KEY_RE.search(key) is not None


def redact_text(text: str) -> str:
    """Apply every credential pattern.  Idempotent."""
    return redact_credential_literals(_ASSIGNMENT_PATTERN.sub(_redact_assignment, text))


def redact_credential_literals(text: str) -> str:
    """Mask flags, headers, URLs, private keys and tokens after assignment handling."""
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
        return obj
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
