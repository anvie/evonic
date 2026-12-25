"""Request-local system blocks. Never retain prompts, identities or KV across turns."""


def with_turn_prefix(messages, skills, state, clock):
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
    return prefix + messages[end:]
