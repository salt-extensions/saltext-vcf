# pylint: disable=broad-exception-caught
"""Run an upgrade state and report its progress to the Salt master.

Every step fires ``<tag>/start`` before and ``<tag>/end`` after it runs, using ``event.send`` so the
events reach the master's event bus (watch them with ``salt-run state.event``). Events are skipped in
test mode, can be switched off with ``events=False``, and a failure to send one never fails the state.
"""

import logging
import time
from datetime import datetime
from datetime import timezone

log = logging.getLogger(__name__)


def send_progress_event(salt_funcs, tag, payload, logger=None):
    """Fire ``tag`` to the master; never raises (no master, bus down, ...)."""
    try:
        salt_funcs["event.send"](tag, payload)
    except Exception as exc:
        (logger or log).debug("Could not send progress event %s: %s", tag, exc)


def run_with_progress(
    name,
    module_func,
    kwargs,
    *,
    salt_funcs,
    test,
    dry_run_aware,
    tag,
    base,
    summarize=None,
    logger=None,
):
    """Call ``module_func`` and return a state result, announcing start and end to the master.

    ``tag`` is the event tag without the phase; ``base`` is the identifying data sent with both events
    (state id, step, ...). ``summarize(result_data)`` picks what to send from the module's result data.
    """
    logger = logger or log
    ret = {"name": name, "result": True, "changes": {}, "comment": ""}
    events = bool(kwargs.pop("events", True)) and not test

    def emit(phase, **data):
        if events:
            payload = {
                **base,
                "phase": phase,
                "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                **data,
            }
            send_progress_event(salt_funcs, f"{tag}/{phase}", payload, logger)

    started = time.monotonic()
    emit("start")
    result = {}
    try:
        if dry_run_aware:
            kwargs["dry_run"] = test
        result = salt_funcs[module_func](**kwargs)
    except Exception as exc:
        logger.exception("%s state failed", module_func)
        ret["result"] = False
        ret["comment"] = str(exc)
        errors = getattr(exc, "details", None)
        if errors:  # the structured causes (failed prechecks, ...) next to the readable comment
            ret["changes"] = {"errors": errors}
    else:
        ret["result"] = bool(result.get("success", result.get("result", True)))
        ret["comment"] = result.get("comment", "")
        ret["changes"] = result.get("changes", {}) if result.get("changed") else {}
        if result.get("changed") and test:
            ret["result"] = None
    data = result.get("data") or {}
    emit(
        "end",
        result=ret["result"],
        changed=bool(result.get("changed")),
        comment=ret["comment"],
        duration=round(time.monotonic() - started, 1),
        data=summarize(data) if summarize else {},
        **(
            {"errors": ret["changes"]["errors"]}
            if ret["result"] is False and "errors" in ret["changes"]
            else {}
        ),
    )
    return ret
