"""Turn Fleet Lifecycle task and error payloads into readable failure messages.

Fleet Lifecycle reports problems in several shapes: precheck groups with per-check ``issue`` objects,
``messages`` lists on plan components, and localizable messages (``localizedMessage`` /
``defaultMessage``) on tasks and HTTP error bodies. :func:`extract_issues` walks any payload and
collects them into one flat list, so the caller does not need to know where a given appliance version
puts them.
"""

import json

FAILED_STATES = ("FAILED", "CANCELED", "ERROR")
ERROR_KEYS = ("error", "errorMessage", "failureReason", "statusMessage", "detail", "message")


def message_text(value):
    """Text of a LocalizableMessage, a plain string, or ``None``."""
    if isinstance(value, str):
        return value or None
    if isinstance(value, dict):
        return value.get("localizedMessage") or value.get("defaultMessage") or None
    return None


def _issue(source, **fields):
    return {"source": source, **{k: v for k, v in fields.items() if v not in (None, "")}}


def extract_issues(node, source=None):
    """Collect every problem found anywhere in ``node`` as a list of dicts.

    Each issue has ``severity``, ``message`` and, when known, ``source`` (component or task),
    ``check``, ``resource``, ``id``, ``resolution`` and ``status``.
    """
    found = []
    _walk(node, source, found)
    seen, unique = set(), []
    for item in found:
        key = (item.get("check"), item.get("message"), item.get("resolution"), item.get("severity"))
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique


def _walk(node, source, found):
    if isinstance(node, list):
        for item in node:
            _walk(item, source, found)
        return
    if not isinstance(node, dict):
        return
    status = node.get("status")
    issue = node.get("issue")
    if isinstance(issue, dict):  # a Precheck: one check with its issue
        found.append(
            _issue(
                source,
                severity=issue.get("type") or "ERROR",
                check=message_text(node.get("name")) or node.get("id"),
                resource=node.get("resourceName") or node.get("resourceId"),
                status=status,
                id=issue.get("id"),
                message=message_text(issue.get("message")),
                resolution=message_text(issue.get("resolution")),
            )
        )
    elif (
        status in FAILED_STATES
        and "prechecks" not in node
        and node.get("id")
        and isinstance(
            node.get("name"), dict
        )  # a precheck's name is a LocalizableMessage; a task's is text
    ):
        # a failed precheck that carries no issue text
        found.append(
            _issue(
                source,
                severity="ERROR",
                check=message_text(node.get("name")) or node.get("id"),
                status=status,
                message=f"check {node.get('id')} {status}",
            )
        )
    if node.get("level") in ("ERROR", "WARN") and message_text(node.get("message")):
        found.append(  # an entry of a plan component's ``messages`` list
            _issue(source, severity=node["level"], message=message_text(node["message"]))
        )
    if status in FAILED_STATES and "issue" not in node:  # a failed task with its own error text
        for key in ERROR_KEYS:
            text = message_text(node.get(key))
            if text:
                found.append(_issue(source, severity="ERROR", status=status, message=text))
                break
    for key, value in node.items():
        if key != "issue" and isinstance(value, (dict, list)):
            _walk(value, source, found)


def format_issues(issues, limit=20):
    """Bullet lines for a failure message; the full list stays in the structured details."""
    lines = []
    for item in issues[:limit]:
        where = " / ".join(str(p) for p in (item.get("source"), item.get("check")) if p)
        head = f"[{item.get('severity', 'ERROR')}] " + (f"{where}: " if where else "")
        line = f"  - {head}{item.get('message') or item.get('status') or 'failed'}"
        if item.get("resource"):
            line += f" (resource: {item['resource']})"
        if item.get("resolution"):
            line += f" -> {item['resolution']}"
        lines.append(line)
    if len(issues) > limit:
        lines.append(f"  - ... and {len(issues) - limit} more (see the state's changes/errors)")
    return "\n".join(lines)


def parse_error_body(text):
    """Fields of a Fleet Lifecycle HTTP error body, or ``None`` if it is not one."""
    try:
        body = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(body, dict) or not ({"code", "message", "detail"} & set(body)):
        return None
    return {
        "code": body.get("code"),
        "message": message_text(body.get("message")),
        "detail": body.get("detail"),
        "resolution": message_text(body.get("resolution")),
        "reference_id": body.get("referenceId"),
    }


def format_error_body(parsed):
    """One readable line: code, the most specific text, the resolution and the reference id."""
    text = parsed.get("detail") or parsed.get("message") or "no details"
    parts = [f"{parsed['code']}: {text}" if parsed.get("code") else text]
    if parsed.get("resolution") and parsed["resolution"] != text:
        parts.append(f"resolution: {parsed['resolution']}")
    if parsed.get("reference_id"):
        parts.append(f"referenceId: {parsed['reference_id']}")
    return " | ".join(parts)
