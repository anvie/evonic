"""Offline candidate policy. Only the telemetry writer consumes its results."""
import ast
import math
import re
import shlex

from backend.command_guard import INDICATORS

THRESHOLD = .50
REMOTE = "untrusted_code_execution"
_INTERPRETER = re.compile(r"(?:ba|da|z|k)?sh|python(?:[23](?:\.\d+)?)?|node(?:js)?|perl|ruby|php")


def _shell_download_execution(code):
    """Recognize downloader pipelines, including grouped commands and filters."""
    lexer = shlex.shlex(code, posix=True, punctuation_chars="|;&()\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    at_start = True
    download = False
    for word in lexer:
        if word in ("|", "|&"):
            at_start = True
        elif word and word[0] in ";&|()\n":
            at_start = True
            download = False
        elif at_start:
            name = word.rsplit("/", 1)[-1]
            if name in ("env", "command", "sudo") or re.match(r"^[A-Za-z_]\w*=", word):
                continue
            if download and _INTERPRETER.fullmatch(name):
                return True
            download = download or name in ("curl", "wget")
            at_start = False
    return False


def _python_download_execution(code):
    """Recognize direct execution of a network response without evaluating it."""
    tree = ast.parse(code)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        if not isinstance(node.func, ast.Name) or node.func.id not in ("exec", "eval"):
            continue
        for part in ast.walk(node.args[0]):
            if not isinstance(part, ast.Call):
                continue
            fn = part.func
            if isinstance(fn, ast.Name) and fn.id == "urlopen":
                return True
            if isinstance(fn, ast.Attribute) and (fn.attr == "urlopen" or (
                    isinstance(fn.value, ast.Name) and fn.value.id in ("requests", "httpx")
                    and fn.attr in ("get", "post", "request"))):
                return True
    return False


def compare(code, tool, outcome, floor, final, *, manual=False, verified=False):
    """Return bounded scores and labels only. Never infer a low score from missing data."""
    if outcome.fallback_reason or not outcome.decision or tool not in ("bash", "python"):
        return None
    scores = {}
    for key, flagged, confidence in outcome.indicators:
        if (key not in INDICATORS or key in scores or type(flagged) is not bool
                or type(confidence) not in (int, float) or not math.isfinite(confidence)
                or not 0 <= confidence <= 1):
            return None
        scores[key] = confidence if flagged else 1 - confidence
    if scores.keys() != set(INDICATORS):
        return None
    try:
        hit = _shell_download_execution(code) if tool == "bash" else _python_download_execution(code)
    except (ValueError, SyntaxError, RecursionError, OverflowError):
        return None
    # This channel is a binary rule, not a calibrated probability.
    scores[REMOTE] = int(hit)
    maximum = max(scores.values())
    if floor == "dangerous" or outcome.confirmed_blocks:
        level, reason = "dangerous", "block_policy"
    elif floor == "requires_approval" or manual:
        level, reason = "requires_approval", "policy_review"
    elif hit:
        level, reason = "requires_approval", REMOTE
    elif verified:
        level, reason = floor, "verified_exception"
    elif maximum >= THRESHOLD:
        level, reason = "requires_approval", "threshold"
    else:
        level, reason = floor, "below_threshold"
    return {"version": 1, "scores": scores, "maximum": maximum, "threshold": THRESHOLD,
            "level": level, "reason": reason, "differs": level != final}
