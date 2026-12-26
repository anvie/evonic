"""Request-local system blocks. Never retain prompts, identities or KV across turns."""
import json

# Keep short instructions close to the tool call. Only deduplicate long,
# fully intact copies, where the saved context is substantial.
_MIN_SKILL_CHARS = 4096


def _skill_result(content, skills):
    """Remove only a canonical success payload's exact duplicate instruction field."""
    if (not isinstance(content, str) or not _MIN_SKILL_CHARS <= len(content) <= 65536
            or '"system_md"' not in content):
        return content
    try:
        result = json.loads(content)
    except (ValueError, RecursionError):
        return content
    if not isinstance(result, dict) or result.keys() - {"id", "status", "message", "system_md"}:
        return content
    sid, text = result.get("id"), result.get("system_md")
    if (result.get("status") not in ("success", "loaded")
            or not isinstance(sid, str) or not sid
            or not isinstance(text, str) or len(text) < _MIN_SKILL_CHARS or text != skills.get(sid)
            or not isinstance(result.get("message", ""), str)):
        return content
    # Reject duplicate keys and custom encodings instead of silently rewriting them.
    if json.dumps(result, separators=(",", ":")) != content and json.dumps(result) != content:
        return content
    del result["system_md"]
    return json.dumps(result, separators=(",", ":"))


def _project_skill_results(snapshot, skills):
    """Replace dictionaries on the new request list, never in shared chat history."""
    for i, msg in enumerate(snapshot):
        if msg.get("role") != "assistant":
            continue
        calls = msg.get("tool_calls")
        if not isinstance(calls, list) or not calls or i + len(calls) >= len(snapshot):
            continue
        skill_calls = [n for n, c in enumerate(calls)
                       if isinstance(c, dict) and isinstance(c.get("function"), dict)
                       and c["function"].get("name") == "use_skill"]
        if not skill_calls:
            continue
        ids = [call.get("id") for call in calls if isinstance(call, dict)]
        if (len(ids) != len(calls) or not all(isinstance(cid, str) and cid for cid in ids)
                or len(set(ids)) != len(ids)):
            continue
        results = snapshot[i + 1:i + 1 + len(calls)]
        if any(r.get("role") != "tool" or r.get("tool_call_id") != cid
               for r, cid in zip(results, ids)):
            continue
        for n in skill_calls:
            result = results[n]
            if result.get("name", "use_skill") != "use_skill" or result.get("error"):
                continue
            content = _skill_result(result.get("content"), skills)
            if content is not result.get("content"):
                snapshot[i + 1 + n] = {**result, "content": content}


def with_turn_prefix(messages, skills, state, clock, *, deduplicate=True):
    """Keep the common prefix ahead of live state, then the per-turn clock.

    Preserve system authority and the original ordering of conversation messages.
    Build from canonical history every time. No matching of headings in arbitrary
    user, KB, summary or skill text, even after an epoch change.
    """
    if not (skills or state or clock):
        return messages

    end = 0
    while end < len(messages) and messages[end].get("role") == "system":
        end += 1
    prefix = messages[:end]
    # Match the previous insert-at-one order for multiple active skills.
    at = min(1, end)
    prefix[at:at] = [
        {"role": "system", "content": f"## Skill Context: {key}\n\n{skills[key]}"}
        for key in reversed(skills)
    ]
    for block in (state, clock):
        if block:
            prefix.append({"role": "system", "content": block})
    snapshot = prefix + messages[end:]
    if deduplicate and any(isinstance(md, str) and len(md) >= _MIN_SKILL_CHARS
                           for md in skills.values()):
        _project_skill_results(snapshot, skills)
    return snapshot
