"""Argument coercion helpers for the kanban skill tools.

LLMs frequently emit numeric tool arguments without quotes (``task_id: 947``)
even when the JSON schema declares a string.  Calling ``.strip()`` directly on
such a value raises ``AttributeError: 'int' object has no attribute 'strip'``
and the whole tool call fails.  These helpers normalise the raw argument first.
"""


def as_text(value) -> str:
    """Return ``value`` as a trimmed string; empty string for missing values."""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def as_task_id(value) -> str:
    """Return a normalised task id: trimmed, without a leading ``#``."""
    return as_text(value).lstrip("#").strip()
