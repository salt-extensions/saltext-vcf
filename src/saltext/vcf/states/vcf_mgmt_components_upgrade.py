"""Management components upgrade states.

Progress events: every state fires ``vcf/mgmt-upgrade/<component>/<step>/start`` when it begins and
``.../end`` when it finishes to the Salt master's event bus (``event.send``), so a run can be tracked
from the master, for example::

    salt-run state.event tagmatch='vcf/mgmt-upgrade/*' pretty=True

``<component>`` is the componentType in lower case (``all`` for plan-level steps) and ``<step>`` is one
of ``ready``, ``select-version``, ``plan``, ``validate``, ``precheck``, ``upgrade``, ``report``. The ``end`` event carries
``result`` (True/False/None), ``comment``, ``duration`` and, for component steps, ``component_index``
of ``components_total``. Events are not sent in test mode, and sending can never fail a state; pass
``events: False`` to turn them off.
"""

import logging

from saltext.vcf.clients.mgmt_components_upgrade import UPGRADE_ORDER
from saltext.vcf.utils.state_progress import run_with_progress

log = logging.getLogger(__name__)
__virtualname__ = "vcf_mgmt_components_upgrade"

EVENT_PREFIX = "vcf/mgmt-upgrade"
STEPS = {
    "validate_ready": "ready",
    "configure_plan": "plan",
    "select_latest_version": "select-version",
    "validate_component": "validate",
    "precheck_component": "precheck",
    "upgrade_component": "upgrade",
    "report_component": "report",
    "apply_upgrade": "upgrade",
    "full_upgrade": "full-upgrade",
    "report": "report",
}
# Result data worth sending to the master (the full result can be large).
EVENT_DATA_KEYS = ("component", "target_version", "plan_id", "pending", "results", "warnings")


def __virtual__():
    return __virtualname__


def _event_base(name, func, kwargs):
    """Identify the step for the master: state id, component, step and where it is in the order."""
    component_type = kwargs.get("component_type")
    base = {
        "workflow": "mgmt-components-upgrade",
        "state_id": name,
        "step": STEPS.get(func, func),
        "component_type": component_type or "all",
    }
    if component_type:
        order = [t for t, _ in UPGRADE_ORDER]
        if component_type in order:
            base["component_index"] = order.index(component_type) + 1
            base["components_total"] = len(order)
    return base


def _summarize(data):
    return {k: v for k, v in data.items() if k in EVENT_DATA_KEYS}


def _run(name, func, dry_run_aware, kwargs):
    base = _event_base(name, func, kwargs)
    return run_with_progress(
        name,
        f"vcf_mgmt_components_upgrade.{func}",
        kwargs,
        salt_funcs=__salt__,
        test=__opts__.get("test", False),
        dry_run_aware=dry_run_aware,
        tag=f"{EVENT_PREFIX}/{base['component_type'].lower()}/{base['step']}",
        base=base,
        summarize=_summarize,
        logger=log,
    )


def ready_validated(name, **kwargs):
    return _run(name, "validate_ready", False, kwargs)


def latest_version_selected(name, **kwargs):
    return _run(name, "select_latest_version", True, kwargs)


def plan_configured(name, **kwargs):
    return _run(name, "configure_plan", True, kwargs)


def component_validated(name, **kwargs):
    return _run(name, "validate_component", False, kwargs)


def component_prechecked(name, **kwargs):
    return _run(name, "precheck_component", True, kwargs)


def component_upgraded(name, **kwargs):
    return _run(name, "upgrade_component", True, kwargs)


def component_reported(name, **kwargs):
    return _run(name, "report_component", True, kwargs)


def upgrade_applied(name, **kwargs):
    return _run(name, "apply_upgrade", True, kwargs)


def full_upgrade(name, **kwargs):
    return _run(name, "full_upgrade", True, kwargs)


def reported(name, **kwargs):
    return _run(name, "report", False, kwargs)
