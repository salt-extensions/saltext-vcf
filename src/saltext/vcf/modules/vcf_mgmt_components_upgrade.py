# pylint: disable=broad-exception-caught,consider-using-f-string
"""Upgrade the VCF management components from VCF Operations.

Pillar section ``fleet_lcm`` (shared with ``vcf_fleet_lcm``) supplies ``host`` (the Fleet Lifecycle
FQDN from VCF Operations Build > Lifecycle > VCF Management > Upgrade), ``ops_host`` (the VCF
Operations FQDN that brokers the token exchange), ``username`` / ``password`` (VCF Operations
credentials) and ``verify_ssl``.
"""

import logging

from saltext.vcf.clients.fleet_lcm import CommandExecutionError
from saltext.vcf.clients.fleet_lcm import FleetLcmError
from saltext.vcf.clients.mgmt_components_upgrade import BLOCKING_STATUSES
from saltext.vcf.clients.mgmt_components_upgrade import SKIP_STATUSES
from saltext.vcf.clients.mgmt_components_upgrade import UPGRADE_ORDER
from saltext.vcf.clients.mgmt_components_upgrade import MgmtComponentsUpgradeClient
from saltext.vcf.clients.mgmt_components_upgrade import release_version
from saltext.vcf.utils.config import as_bool
from saltext.vcf.utils.config import as_int
from saltext.vcf.utils.config import get_section
from saltext.vcf.utils.fleet_errors import extract_issues
from saltext.vcf.utils.fleet_errors import format_issues

log = logging.getLogger(__name__)
__virtualname__ = "vcf_mgmt_components_upgrade"


def __virtual__():
    return __virtualname__


def _missing(value):
    return not value or str(value).strip() in ("**********", "None", "")


def _client(
    host=None, ops_host=None, username=None, password=None, verify_ssl=None, timeout=None, **_
):
    cfg = get_section(globals().get("__salt__", {}), "fleet_lcm", {})
    host = host or cfg.get("host")
    ops_host = ops_host or cfg.get("ops_host")
    if _missing(host):
        raise CommandExecutionError(
            "Missing fleet_lcm host. Pass host or set the fleet_lcm pillar to the Fleet Lifecycle FQDN."
        )
    if _missing(ops_host):
        raise CommandExecutionError(
            "Missing fleet_lcm ops_host. Pass ops_host or set the fleet_lcm pillar to the VCF Operations FQDN."
        )
    return MgmtComponentsUpgradeClient(
        host=host,
        ops_host=ops_host,
        username=username or cfg.get("username") or "admin",
        password=password or cfg.get("password"),
        verify_ssl=as_bool(cfg.get("verify_ssl") if verify_ssl is None else verify_ssl, False),
        timeout=as_int(timeout or cfg.get("timeout"), 300),
        logger=log,
    )


def _result(changed, comment, data=None):
    return {
        "changed": bool(changed),
        "success": True,
        "result": True,
        "comment": comment,
        "data": data or {},
        "changes": data or {} if changed else {},
    }


def _order(order):
    """``order`` is a list of componentType names; labels default to the type name."""
    if not order:
        return None
    types = order.replace(",", " ").split() if isinstance(order, str) else order
    labels = dict(UPGRADE_ORDER)
    return [(str(t), labels.get(str(t), str(t))) for t in types]


def _order_from_pillar(order):
    if order:
        return order
    return get_section(globals().get("__salt__", {}), "fleet_lcm", {}).get("upgrade_order")


def _context(client, target_version, order=None, plan_id=None):
    """Resolve plan, release, desired state and the ordered component queue."""
    release = client.select_release(client.list_releases(), target_version)
    plan, plan_warnings = client.select_plan(client.list_plans(), plan_id)
    desired = client.desired_state(release)
    queue, warnings = client.build_queue(
        client.list_components(), release, _order(_order_from_pillar(order))
    )
    plan_components = client.get_plan_components(plan["id"])
    for comp in queue:
        in_plan = plan_components.get(comp["id"])
        comp["status"] = in_plan.get("status") if in_plan else None
        comp["depends_on"] = (in_plan or {}).get("dependsOn") or []
        if not in_plan:
            warnings.append(
                f"{comp['label']} is not in upgrade plan {plan['id']}; readiness unknown."
            )
    return {
        "plan_id": plan["id"],
        "target_version": release_version(release),
        "desired_state": desired,
        "plan_up_to_date": client.plan_matches(plan, desired),
        "queue": queue,
        "warnings": plan_warnings + warnings,
    }


def validate_ready(target_version=None, order=None, plan_id=None, **kwargs):
    """Authenticate and confirm a plan, a target release and the ordered component queue exist."""
    ctx = _context(_client(**kwargs), target_version, order, plan_id)
    for warning in ctx["warnings"]:
        log.warning(warning)
    return _result(
        False,
        "VCF management components upgrade to {} is available; order: {}".format(
            ctx["target_version"], " -> ".join(c["label"] for c in ctx["queue"])
        ),
        ctx,
    )


def select_latest_version(
    target_version=None,
    plan_id=None,
    force=True,
    include_existing=True,
    timeout_seconds=3600,
    poll_interval_seconds=15,
    dry_run=False,
    **kwargs,
):
    """Select the latest release as the plan's target, as choosing it in the UI does.

    Same steps as ``select-latest-version-vcf-ops.sh``: find the upgrade plan, take the latest release
    from ``target-versions``, build its desired software (every component at its newest version) and
    PATCH the plan, then wait for the plan to be ``READY`` on that release. ``target_version`` selects
    that release instead of the latest.

    With ``force`` (the default) the selection is submitted even when the plan already targets the
    release, like the script and the UI do; that refreshes the plan's per-component status. If the
    appliance refuses such a redundant re-selection (HTTP 4xx), that is tolerated: the plan already
    targets the release. Without ``force`` an up-to-date plan is left alone.

    Like the script ("Set to latest versions" then "Save"), every component already on the plan is kept:
    those in the release at their highest version, the others (``include_existing``) at the plan's
    version. If the appliance answers 403 to that
    (``VCF_FLEET_ADMIN`` may not target some types), the selection is retried with the release's
    components only.
    """
    client = _client(**kwargs)
    release = client.select_release(client.list_releases(), target_version)
    plan, plan_warnings = client.select_plan(client.list_plans(), plan_id)
    release_only = client.desired_state(release)
    desired = (
        client.desired_state(release, plan) if as_bool(include_existing, True) else release_only
    )
    target = release_version(release)
    previous = (((plan.get("spec") or {}).get("desiredSoftware")) or {}).get("version")
    already = client.plan_matches(plan, desired)
    data = {
        "plan_id": plan["id"],
        "target_version": target,
        "previous_version": previous,
        "already_selected": already,
        "components": [c["type"] for c in desired["spec"]["desiredSoftware"]["components"]],
        "warnings": plan_warnings,
    }
    on_plan = {
        c.get("type"): c.get("version")
        for c in ((plan.get("spec") or {}).get("desiredSoftware") or {}).get("components") or []
    }
    data["versions"] = [  # "Target version in plan" -> "New target version", as the UI lists them
        {"type": c["type"], "from": on_plan.get(c["type"]), "to": c["version"]}
        for c in desired["spec"]["desiredSoftware"]["components"]
    ]
    for warning in plan_warnings:
        log.warning(warning)
    if already and not as_bool(force, True):
        return _result(
            False, f"Latest version {target} is already selected on plan {plan['id']}", data
        )
    if as_bool(dry_run, False):
        return _result(
            not already,
            f"Latest version {target} would be selected on plan {plan['id']}"
            + (" (already selected; it would be re-submitted)" if already else ""),
            data,
        )
    timeout, poll = as_int(timeout_seconds, 3600), as_int(poll_interval_seconds, 15)
    try:
        try:
            task_id = client.set_desired_state(plan["id"], desired)
        except FleetLcmError as exc:
            if exc.status_code != 403 or desired == release_only:
                raise
            dropped = sorted(
                {c["type"] for c in desired["spec"]["desiredSoftware"]["components"]}
                - {c["type"] for c in release_only["spec"]["desiredSoftware"]["components"]}
            )
            log.warning(
                "The appliance refused the selection with the extra component types %s (%s); "
                "retrying with the release's components only",
                ", ".join(dropped),
                exc,
            )
            desired = release_only
            data["fallback_release_only"] = dropped
            task_id = client.set_desired_state(plan["id"], desired)
    except FleetLcmError as exc:
        if already and exc.status_code and 400 <= exc.status_code < 500:
            log.warning(
                "Re-selecting %s on plan %s was refused (%s); it is already selected",
                target,
                plan["id"],
                exc,
            )
            return _result(
                False, f"Latest version {target} is already selected on plan {plan['id']}", data
            )
        raise
    if task_id:
        data["task"] = client.wait_for_task(task_id, timeout, poll)
    data["plan"] = client.wait_for_plan_ready(plan["id"], desired, timeout, poll)
    comment = f"Latest version {target} selected on plan {plan['id']}"
    if previous and previous != target:
        comment += f" (was {previous})"
    elif already:
        comment += " (re-selected; it was already the target)"
    if data.get("fallback_release_only"):
        comment += (
            "; the appliance refused {}, so only the release's components were listed".format(
                ", ".join(data["fallback_release_only"])
            )
        )
    return _result(not already, comment, data)


def configure_plan(
    target_version=None,
    order=None,
    plan_id=None,
    timeout_seconds=3600,
    poll_interval_seconds=15,
    dry_run=False,
    **kwargs,
):
    """Patch the active upgrade plan with the desired software of the target release."""
    client = _client(**kwargs)
    ctx = _context(client, target_version, order, plan_id)
    target = ctx["target_version"]
    if ctx["plan_up_to_date"]:
        return _result(False, f"Upgrade plan {ctx['plan_id']} already targets {target}", ctx)
    if as_bool(dry_run, False):
        return _result(True, f"VCF management components plan for {target} would be submitted", ctx)
    timeout, poll = as_int(timeout_seconds, 3600), as_int(poll_interval_seconds, 15)
    task_id = client.set_desired_state(ctx["plan_id"], ctx["desired_state"])
    if task_id:
        ctx["task"] = client.wait_for_task(task_id, timeout, poll)
    ctx["plan"] = client.wait_for_plan_ready(ctx["plan_id"], ctx["desired_state"], timeout, poll)
    return _result(True, f"VCF management components plan for {target} configured", ctx)


def apply_upgrade(
    target_version=None,
    order=None,
    plan_id=None,
    timeout_seconds=7200,
    poll_interval_seconds=15,
    dry_run=False,
    **kwargs,
):
    """Upgrade the components one at a time in the mandatory order: precheck, apply, wait.

    The first failure raises, so later components are never upgraded on top of a failed one.
    Components already at the desired version are skipped.
    """
    client = _client(**kwargs)
    ctx = _context(client, target_version, order, plan_id)
    target = ctx["target_version"]
    pending = [
        c
        for c in ctx["queue"]
        if c.get("status") not in SKIP_STATUSES
        and not (c["current"] and str(c["current"]) == str(c["desired"]))
    ]
    ctx["pending"] = [c["label"] for c in pending]
    if not pending:
        return _result(False, f"All management components are already at {target}", ctx)
    if as_bool(dry_run, False):
        return _result(
            True,
            "VCF management components upgrade to {} would run in order: {}".format(
                target, " -> ".join(c["label"] for c in pending)
            ),
            ctx,
        )
    timeout, poll = as_int(timeout_seconds, 7200), as_int(poll_interval_seconds, 15)
    busy = client.running_workflows()
    if busy:
        raise CommandExecutionError(
            "Upgrade tasks are already running ({}); not starting another. Wait for them to finish.".format(
                ", ".join(f"{t.get('resourceType')} {t.get('type')}" for t in busy)
            )
        )
    ctx["results"] = []
    for comp in pending:
        # Re-check live: the previous upgrade changes this component's readiness.
        live = client.get_plan_components(ctx["plan_id"], comp["id"]).get(comp["id"])
        if live and live.get("status") in SKIP_STATUSES:
            log.info("%s is %s; skipping", comp["label"], live["status"])
            ctx["results"].append({"component": comp["label"], "skipped": live["status"]})
            continue
        if live and live.get("status") in BLOCKING_STATUSES:
            raise CommandExecutionError(
                "{} is not ready to upgrade ({}); not continuing, so later components stay untouched.".format(
                    comp["label"], client.component_problem(live)
                )
            )
        log.info("Upgrading %s %s to %s", comp["label"], comp["fqdn"], comp["desired"])
        pre_task = client.precheck(ctx["plan_id"], comp["id"])
        client.assert_scope(pre_task, comp["id"])
        pre = _wait_task(
            client, ctx["plan_id"], comp["id"], comp["label"], "precheck", pre_task, timeout, poll
        )
        done = _wait_task(
            client,
            ctx["plan_id"],
            comp["id"],
            comp["label"],
            "upgrade",
            client.apply(ctx["plan_id"], comp["id"]),
            timeout,
            poll,
        )
        ctx["results"].append(
            {"component": comp["label"], "precheck": pre["status"], "apply": done["status"]}
        )
    return _result(True, f"VCF management components upgrade to {target} completed", ctx)


def full_upgrade(
    target_version=None,
    order=None,
    plan_id=None,
    plan_timeout_seconds=3600,
    apply_timeout_seconds=7200,
    poll_interval_seconds=15,
    dry_run=False,
    **kwargs,
):
    """Validate, configure the plan, then upgrade every component in order."""
    ready = validate_ready(target_version, order, plan_id, **kwargs)
    target = ready["data"]["target_version"]
    steps = {
        "plan": configure_plan(
            target, order, plan_id, plan_timeout_seconds, poll_interval_seconds, dry_run, **kwargs
        ),
        "apply": apply_upgrade(
            target, order, plan_id, apply_timeout_seconds, poll_interval_seconds, dry_run, **kwargs
        ),
    }
    return _result(
        any(s["changed"] for s in steps.values()),
        f"VCF management components full upgrade to {target} completed/submitted",
        {"ready": ready["data"], **{k: v["data"] for k, v in steps.items()}},
    )


# ---- Per-component steps -------------------------------------------------------------------------
# One validate / precheck / upgrade / report step per component, so a state run shows exactly which
# component and which step failed. Every step is idempotent (a component already at target is a
# no-op), so the next run resumes from the component that failed.


def _component_label(component_type):
    return dict(UPGRADE_ORDER).get(component_type, component_type)


def _component_context(client, component_type, target_version=None, plan_id=None):
    """Resolve the plan, release and the inventory instances of one component type."""
    label = _component_label(component_type)
    release = client.select_release(client.list_releases(), target_version)
    plan, plan_warnings = client.select_plan(client.list_plans(), plan_id)
    items, warnings = client.build_queue(
        client.list_components(), release, [(component_type, label)], strict=False
    )
    plan_components = client.get_plan_components(plan["id"])
    for item in items:
        in_plan = plan_components.get(item["id"])
        item["status"] = in_plan.get("status") if in_plan else None
        item["depends_on"] = (in_plan or {}).get("dependsOn") or []
        item["plan_component"] = in_plan  # raw status/messages/dependsOn, for error messages
        if not in_plan:
            warnings.append(f"{label} is not in upgrade plan {plan['id']}; readiness unknown.")
    return {
        "component": label,
        "component_type": component_type,
        "plan_id": plan["id"],
        "target_version": release_version(release),
        "items": items,
        "warnings": plan_warnings + warnings,
    }


def _at_target(item):
    return item.get("status") in SKIP_STATUSES or bool(
        item["current"] and str(item["current"]) == str(item["desired"])
    )


def _require_ready(client, ctx, item, live=None):
    """Raise unless the component is ready to be upgraded, using the live plan status when given."""
    source = live or item.get("plan_component") or item
    if source.get("status") in BLOCKING_STATUSES:
        raise CommandExecutionError(
            "{} is not ready to upgrade ({}); not continuing.".format(
                ctx["component"], client.component_problem(source)
            )
        )


def _wait_task(client, plan_id, component_id, label, kind, task_id, timeout, poll):
    """Wait for a precheck/apply task; when it fails, say which component and why.

    The task's own causes (failed prechecks, failed child workflows) are merged with the plan
    component's ``messages``, so the error names the component, the step and every problem found.
    Timeouts pass through untouched: the task may still be running.
    """
    try:
        return client.wait_for_task(task_id, timeout, poll)
    except FleetLcmError as exc:
        if not exc.task_status:
            raise
        details = list(exc.details)
        try:
            in_plan = client.get_plan_components(plan_id, component_id).get(component_id) or {}
            known = {(d.get("message"), d.get("severity")) for d in details}
            for issue in extract_issues({"messages": in_plan.get("messages") or []}, label):
                if (issue.get("message"), issue.get("severity")) not in known:
                    details.append(issue)
        except Exception as inner:  # never hide the original failure
            log.debug("Could not read the plan messages for %s: %s", label, inner)
        message = f"{label} {kind} failed (task {task_id}, status {exc.task_status})"
        message += f":\n{format_issues(details)}" if details else f". {exc}"
        raise FleetLcmError(
            message, details=details, task_status=exc.task_status, status_code=exc.status_code
        ) from exc


def _refuse_if_busy(client):
    busy = client.running_workflows()
    if busy:
        raise CommandExecutionError(
            "Upgrade tasks are already running ({}); not starting another. Wait for them to finish.".format(
                ", ".join(f"{t.get('resourceType')} {t.get('type')}" for t in busy)
            )
        )


def validate_component(component_type, target_version=None, plan_id=None, **kwargs):
    """Check one component: deployed, in the plan, and not blocked."""
    client = _client(**kwargs)
    ctx = _component_context(client, component_type, target_version, plan_id)
    label, target = ctx["component"], ctx["target_version"]
    for warning in ctx["warnings"]:
        log.warning(warning)
    if not ctx["items"]:
        return _result(
            False, f"{label} is not deployed or not in the release; nothing to upgrade", ctx
        )
    pending = [i for i in ctx["items"] if not _at_target(i)]
    if not pending:
        return _result(False, f"{label} is already at {target}", ctx)
    for item in pending:
        _require_ready(client, ctx, item)
    return _result(
        False,
        "{} is ready: {} -> {}".format(
            label, ", ".join(str(i["current"]) for i in pending), pending[0]["desired"]
        ),
        ctx,
    )


def _run_component(
    kind,
    component_type,
    target_version,
    plan_id,
    timeout_seconds,
    poll_interval_seconds,
    dry_run,
    kwargs,
    scope_wait_seconds=15,
):
    client = _client(**kwargs)
    ctx = _component_context(client, component_type, target_version, plan_id)
    label, target = ctx["component"], ctx["target_version"]
    if not ctx["items"]:
        return _result(
            False, f"{label} is not deployed or not in the release; no {kind} needed", ctx
        )
    pending = [i for i in ctx["items"] if not _at_target(i)]
    if not pending:
        return _result(False, f"{label} is already at {target}; no {kind} needed", ctx)
    if as_bool(dry_run, False):
        return _result(True, f"{label} {kind} for {target} would be submitted", ctx)
    timeout, poll = as_int(timeout_seconds, 7200), as_int(poll_interval_seconds, 15)
    _refuse_if_busy(client)
    ctx["results"] = []
    for item in pending:
        # The live status can change while earlier components upgrade.
        live = client.get_plan_components(ctx["plan_id"], item["id"]).get(item["id"])
        _require_ready(client, ctx, item, live)
        if live and live.get("status") in SKIP_STATUSES:
            ctx["results"].append({"fqdn": item["fqdn"], "skipped": live["status"]})
            continue
        if kind == "precheck":
            task_id = client.precheck(ctx["plan_id"], item["id"])
            client.assert_scope(task_id, item["id"], wait_seconds=as_int(scope_wait_seconds, 15))
        else:
            task_id = client.apply(ctx["plan_id"], item["id"])
        done = _wait_task(client, ctx["plan_id"], item["id"], label, kind, task_id, timeout, poll)
        ctx["results"].append({"fqdn": item["fqdn"], kind: done["status"], "task_id": task_id})
    return _result(True, f"{label} {kind} for {target} completed", ctx)


def precheck_component(
    component_type,
    target_version=None,
    plan_id=None,
    timeout_seconds=3600,
    poll_interval_seconds=15,
    dry_run=False,
    scope_wait_seconds=15,
    **kwargs,
):
    """Precheck one component only. The task's child tasks must cover just that component.

    ``scope_wait_seconds`` is how long to let the appliance create the child tasks before checking
    which components the precheck actually covers.
    """
    return _run_component(
        "precheck",
        component_type,
        target_version,
        plan_id,
        timeout_seconds,
        poll_interval_seconds,
        dry_run,
        kwargs,
        scope_wait_seconds,
    )


def upgrade_component(
    component_type,
    target_version=None,
    plan_id=None,
    timeout_seconds=7200,
    poll_interval_seconds=15,
    dry_run=False,
    **kwargs,
):
    """Apply the upgrade to one component only and wait for it to finish."""
    return _run_component(
        "upgrade",
        component_type,
        target_version,
        plan_id,
        timeout_seconds,
        poll_interval_seconds,
        dry_run,
        kwargs,
    )


def report_component(component_type, target_version=None, plan_id=None, dry_run=False, **kwargs):
    """Verify one component reached the target. Fails when it did not (the run stops there)."""
    client = _client(**kwargs)
    ctx = _component_context(client, component_type, target_version, plan_id)
    label, target = ctx["component"], ctx["target_version"]
    if not ctx["items"]:
        return _result(
            False, f"{label} is not deployed or not in the release; nothing to report", ctx
        )
    behind = [i for i in ctx["items"] if not _at_target(i)]
    if behind and as_bool(dry_run, False):
        return _result(False, f"{label} would be verified at {target} after the upgrade", ctx)
    if behind:
        raise CommandExecutionError(
            "{} is not at {} after the upgrade: {}".format(
                label,
                target,
                ", ".join(f"{i['fqdn']} is {i['current']} ({i['status']})" for i in behind),
            )
        )
    return _result(
        False,
        "{} is at {}: {}".format(
            label, target, ", ".join(f"{i['fqdn']} {i['current']}" for i in ctx["items"])
        ),
        ctx,
    )


def report(plan_id=None, **kwargs):
    client = _client(**kwargs)
    return _result(
        False,
        "VCF management components status collected",
        {
            "plan_id": client.get_upgrade_plan_id(plan_id),
            "available_versions": [release_version(r) for r in client.list_releases()],
            "components": [
                {
                    "type": c.get("componentType"),
                    "fqdn": c.get("fqdn"),
                    "version": c.get("currentVersion") or c.get("version"),
                }
                for c in client.list_components()
            ],
        },
    )


def inspect_api(**kwargs):
    """Return the raw Fleet Lifecycle responses the upgrade logic depends on, for troubleshooting."""
    client = _client(**kwargs)
    paths = (
        "/fleet-lcm/v1/components",
        "/fleet-lcm/v1/upgrade-plans",
        "/fleet-lcm/v1/release-versions/target-versions",
    )
    data = {}
    for path in paths:
        try:
            data[path] = client.request("GET", path)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            data[path] = f"ERROR: {exc}"
    return _result(False, "Raw Fleet Lifecycle responses collected", data)
