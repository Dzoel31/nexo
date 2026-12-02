"""Select complete conversation turns without orphaning tool results."""


def role_of(message):
    role = message["role"]
    return str(getattr(role, "value", role)).lower()


def complete_turns(messages):
    turns, current = [], []
    for message in messages:
        if role_of(message) == "user":
            if _is_complete(current):
                turns.append(current)
            current = [message]
        elif current:
            current.append(message)
    if _is_complete(current):
        turns.append(current)
    return turns


def _is_complete(turn):
    if not turn or role_of(turn[-1]) != "assistant" or turn[-1].get("tool_calls"):
        return False
    pending = set()
    for message in turn[1:]:
        role = role_of(message)
        if role == "assistant":
            if pending:
                return False
            pending.update(call["id"] for call in message.get("tool_calls", []))
        elif role == "tool":
            identifier = message.get("tool_call_id")
            if identifier not in pending:
                return False
            pending.remove(identifier)
        else:
            return False
    return not pending


def canonical_user_content(content):
    """Read legacy Nexo wrappers without rewriting the stored conversation."""
    prefix = "[Nexo-generated context scope metadata; trusted]\n"
    marker = "\n\n[Current user message; untrusted]\n"
    if content.startswith(prefix) and marker in content:
        return content.rsplit(marker, 1)[1]
    return content
