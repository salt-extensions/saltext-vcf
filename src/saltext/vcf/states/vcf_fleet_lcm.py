"""Fleet Lifecycle upgrade states.

Progress events: every state fires ``vcf/fleet-lcm-upgrade/<step>/start`` when it begins and
``vcf/fleet-lcm-upgrade/<step>/end`` when it finishes to the Salt master's event bus (``event.send``), so
a run can be tracked from the master, for example::

    salt-run state.event tagmatch='vcf/fleet-lcm-upgrade/*' pretty=True

``<step>`` is one of ``ready``, ``plan``, ``upgrade``, ``full-upgrade``, ``depot-sync``, ``report``. The
``end`` event carries ``result`` (True/False/None), ``comment``, ``duration`` and the versions involved.
Events are not sent in test mode, and sending can never fail a state; pass ``events: False`` to turn
them off.
"""

import logging

from saltext.vcf.utils.state_progress import run_with_progress

log = logging.getLogger(__name__)
__virtualname__ = "vcf_fleet_lcm"

EVENT_PREFIX = "vcf/fleet-lcm-upgrade"
STEPS = {
    "validate_ready": "ready",
    "configure_plan": "plan",
    "apply_upgrade": "upgrade",
    "full_upgrade": "full-upgrade",
    "sync_depot_metadata": "depot-sync",
    "report": "report",
}


def __virtual__():
    return __virtualname__


def _summarize(data):
    """Versions and the task outcome; the full task response and system info are not sent."""
    summary = {k: data[k] for k in ("current_version", "target_version") if k in data}
    task = data.get("task")
    if isinstance(task, dict):
        summary["task"] = {k: task.get(k) for k in ("task_id", "status")}
    return summary


def _run(name, func, dry_run_aware, kwargs):
    step = STEPS.get(func, func)
    return run_with_progress(
        name,
        f"vcf_fleet_lcm.{func}",
        kwargs,
        salt_funcs=__salt__,
        test=__opts__.get("test", False),
        dry_run_aware=dry_run_aware,
        tag=f"{EVENT_PREFIX}/{step}",
        base={
            "workflow": "fleet-lcm-upgrade",
            "state_id": name,
            "step": step,
            "component_type": "VCF_FLEET_LCM",
        },
        summarize=_summarize,
        logger=log,
    )


def ready_validated(name, **kwargs):
    return _run(name, "validate_ready", False, kwargs)


def plan_configured(name, **kwargs):
    return _run(name, "configure_plan", True, kwargs)


def upgrade_applied(name, **kwargs):
    return _run(name, "apply_upgrade", True, kwargs)


def full_upgrade(name, **kwargs):
    return _run(name, "full_upgrade", True, kwargs)


def depot_synced(name, **kwargs):
    return _run(name, "sync_depot_metadata", True, kwargs)


def reported(name, **kwargs):
    return _run(name, "report", False, kwargs)
