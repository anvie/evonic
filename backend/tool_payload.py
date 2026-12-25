"""Lossless formatting of model-facing tool results, independent of storage."""
import json


def compact_tool_json(content: str) -> str:
    """Compact only containers matching Evonic's default json.dumps byte for byte.

    The round trip protects duplicate keys, numeric spellings and custom RTK
    output. Keep escapes and key order stable, including inside code snippets.
    Skip large historical blobs to bound extra allocations on the replay path.
    """
    if (not isinstance(content, str) or len(content) > 65536
            or not content.startswith(("{", "[")) or not content.endswith(("}", "]"))
            or (": " not in content and ", " not in content)):
        return content
    try:
        value = json.loads(content)
        if json.dumps(value) == content:
            return json.dumps(value, separators=(",", ":"))
    except (ValueError, RecursionError):
        pass
    return content
