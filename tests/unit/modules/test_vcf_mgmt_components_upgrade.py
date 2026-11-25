"""Tests for modules.vcf_mgmt_components_upgrade."""

import pytest

from saltext.vcf.clients.fleet_lcm import FleetLcmError
from saltext.vcf.clients.mgmt_components_upgrade import MgmtComponentsUpgradeClient
from saltext.vcf.modules import vcf_mgmt_components_upgrade as mod

RELEASE = {
    "version": "9.1.0",
    "components": [
        {"type": "VCF_FLEET_DEPOT", "versions": ["9.1.0"]},
        {"type": "VSP", "versions": ["2.0"]},
        {"type": "VCF_SDDC_LCM", "versions": ["9.1.0"]},
    ],
}
INVENTORY = [  # deliberately not in upgrade order
    {"id": "d", "componentType": "VCF_FLEET_DEPOT", "fqdn": "depot", "currentVersion": "9.0.0"},
    {"id": "v", "componentType": "VSP", "fqdn": "vsp", "currentVersion": "1.0"},
    {"id": "s", "componentType": "VCF_SDDC_LCM", "fqdn": "sddc", "currentVersion": "9.0.0"},
]


class FakeClient:
    select_release = staticmethod(MgmtComponentsUpgradeClient.select_release)
    desired_state = staticmethod(MgmtComponentsUpgradeClient.desired_state)
    select_plan = staticmethod(MgmtComponentsUpgradeClient.select_plan)
    plan_matches = staticmethod(MgmtComponentsUpgradeClient.plan_matches)
    component_problem = staticmethod(MgmtComponentsUpgradeClient.component_problem)
    build_queue = staticmethod(MgmtComponentsUpgradeClient.build_queue)

    def __init__(self):
        self.calls = []
        self.fail_on = None
        self.inventory = [dict(c) for c in INVENTORY]

    def list_components(self):
        return self.inventory

    def list_releases(self):
        return [RELEASE]

    def list_plans(self):
        return [{"id": "p1", "status": "READY"}]

    def get_upgrade_plan_id(self, plan_id=None):
        return plan_id or "p1"

    def wait_for_plan_ready(self, plan_id, desired, *_a):
        self.calls.append(("plan-ready", plan_id))
        return {"plan_id": plan_id, "status": "READY"}

    patches = None
    patch_errors = ()  # exceptions raised by successive set_desired_state calls

    def set_desired_state(self, plan_id, desired):
        self.patches = (self.patches or []) + [desired]
        if self.patch_errors:
            error, self.patch_errors = self.patch_errors[0], self.patch_errors[1:]
            if error:
                raise error
        self.calls.append(("plan", plan_id, desired["spec"]["desiredSoftware"]["version"]))

    busy = ()
    scope_error = None
    plan_status = {}  # component id -> UpgradePlanComponent dict; missing means "not in plan"

    def get_plan_components(self, plan_id, component_id=None):
        return {k: {"id": k, **v} for k, v in self.plan_status.items() if component_id in (None, k)}

    def running_workflows(self):
        return list(self.busy)

    def assert_scope(self, task_id, component_id, wait_seconds=15):
        if self.scope_error:
            raise self.scope_error

    def precheck(self, plan_id, component_id):
        self.calls.append(("precheck", component_id))
        return f"pre-{component_id}"

    def apply(self, plan_id, component_id):
        self.calls.append(("apply", component_id))
        return f"apply-{component_id}"

    wait_errors = {}  # task id -> exception to raise from wait_for_task

    def wait_for_task(self, task_id, *_a):
        if task_id in self.wait_errors:
            raise self.wait_errors[task_id]
        if task_id == self.fail_on:
            raise RuntimeError(f"{task_id} failed")
        return {"task_id": task_id, "status": "SUCCEEDED"}


@pytest.fixture
def fake(monkeypatch):
    client = FakeClient()
    monkeypatch.setattr(mod, "_client", lambda **_k: client)
    monkeypatch.setattr(mod, "__salt__", {"pillar.get": lambda *a, **k: {}}, raising=False)
    return client


def test_virtual():
    assert mod.__virtual__() == "vcf_mgmt_components_upgrade"


def test_missing_host_fails(monkeypatch):
    monkeypatch.setattr(mod, "__salt__", {"pillar.get": lambda *a, **k: {}}, raising=False)
    with pytest.raises(Exception, match="host"):
        mod._client()
    with pytest.raises(Exception, match="ops_host"):
        mod._client(host="flt.example")


def test_validate_ready_reports_order(fake):
    res = mod.validate_ready()
    assert res["changed"] is False
    assert (
        "SDDC Lifecycle Mgmt (SDDC LCM) -> Management VCF Services Platform -> Fleet Depot"
        in res["comment"]
    )
    assert [c["id"] for c in res["data"]["queue"]] == ["s", "v", "d"]


def test_full_upgrade_is_sequential_in_mandatory_order(fake):
    res = mod.full_upgrade()
    assert fake.calls == [
        ("plan", "p1", "9.1.0"),
        ("plan-ready", "p1"),
        ("precheck", "s"),
        ("apply", "s"),
        ("precheck", "v"),
        ("apply", "v"),
        ("precheck", "d"),
        ("apply", "d"),
    ]
    assert (
        res["changed"]
        and [r["apply"] for r in res["data"]["apply"]["results"]] == ["SUCCEEDED"] * 3
    )


def test_refuses_to_start_while_upgrade_tasks_are_running(fake):
    fake.busy = [{"resourceType": "OPS", "type": "APPLY"}]
    with pytest.raises(Exception, match="already running.*OPS APPLY"):
        mod.apply_upgrade()
    assert fake.calls == []


def test_plan_wide_precheck_aborts_before_any_apply(fake):
    fake.scope_error = RuntimeError("scoping not honored")
    with pytest.raises(RuntimeError, match="scoping not honored"):
        mod.apply_upgrade()
    assert fake.calls == [("precheck", "s")]  # never reaches an apply


def test_on_target_status_in_plan_skips_component(fake):
    fake.plan_status = {
        "v": {"status": "ON_TARGET"},
        "s": {"status": "ELIGIBLE"},
        "d": {"status": "ELIGIBLE"},
    }
    res = mod.apply_upgrade()
    assert [c for c in fake.calls if c[0] == "apply"] == [("apply", "s"), ("apply", "d")]
    assert res["data"]["pending"] == [
        "SDDC Lifecycle Mgmt (SDDC LCM)",
        "Fleet Depot Service (Software Depot Mgmt)",
    ]


@pytest.mark.parametrize("status", ["INELIGIBLE", "PENDING"])
def test_not_ready_component_stops_the_run_untouched(fake, status):
    fake.plan_status = {
        "s": {"status": "ELIGIBLE"},
        "v": {
            "status": status,
            "dependsOn": ["OPS"],
            "messages": [{"level": "ERROR", "message": {"defaultMessage": "blocked"}}],
        },
        "d": {"status": "ELIGIBLE"},
    }
    with pytest.raises(Exception, match=f"not ready.*status {status}.*blocked.*depends on OPS"):
        mod.apply_upgrade()
    # SDDC LCM went first; VSP and everything after it was never touched.
    assert fake.calls == [("precheck", "s"), ("apply", "s")]


def test_status_changing_during_the_run_is_honoured(fake, monkeypatch):
    """A component that becomes ON_TARGET after an earlier upgrade is skipped via the live re-check."""
    fake.plan_status = {k: {"status": "ELIGIBLE"} for k in "svd"}
    original = fake.apply

    def apply_and_flip(plan_id, component_id):
        if component_id == "s":
            fake.plan_status["v"] = {"status": "ON_TARGET"}
        return original(plan_id, component_id)

    monkeypatch.setattr(fake, "apply", apply_and_flip)
    mod.apply_upgrade()
    assert [c for c in fake.calls if c[0] == "apply"] == [("apply", "s"), ("apply", "d")]


def test_component_missing_from_plan_is_warned_not_blocked(fake):
    res = mod.validate_ready()
    assert any("not in upgrade plan" in w for w in res["data"]["warnings"])
    mod.apply_upgrade()
    assert ("apply", "d") in fake.calls


def test_failure_stops_later_components(fake):
    fake.fail_on = "apply-v"
    with pytest.raises(RuntimeError, match="apply-v failed"):
        mod.apply_upgrade()
    assert ("precheck", "d") not in fake.calls and ("apply", "s") in fake.calls


def test_precheck_failure_never_applies_that_component(fake):
    fake.fail_on = "pre-s"
    with pytest.raises(RuntimeError):
        mod.apply_upgrade()
    assert fake.calls == [("precheck", "s")]


def test_components_at_target_are_skipped(fake):
    fake.inventory[1]["currentVersion"] = "2.0"
    mod.apply_upgrade()
    assert [c for c in fake.calls if c[0] == "apply"] == [("apply", "s"), ("apply", "d")]
    for comp, version in zip(fake.inventory, ["9.1.0", "2.0", "9.1.0"]):
        comp["currentVersion"] = version
    assert mod.apply_upgrade()["changed"] is False


def test_order_override_accepts_string(fake):
    mod.apply_upgrade(order="VCF_FLEET_DEPOT,VCF_SDDC_LCM")
    assert [c for c in fake.calls if c[0] == "apply"] == [("apply", "d"), ("apply", "s")]


def test_dry_run_submits_nothing(fake):
    res = mod.full_upgrade(dry_run=True)
    assert res["changed"] is True and fake.calls == []


def test_unknown_target_version_fails(fake):
    with pytest.raises(Exception, match="not available"):
        mod.validate_ready(target_version="1.0")


def test_configure_plan_waits_for_the_plan_not_a_task(fake):
    """Regression: the PATCH returns the plan; waiting must poll the plan, never GET /tasks/<plan id>."""
    res = mod.configure_plan()
    assert fake.calls == [("plan", "p1", "9.1.0"), ("plan-ready", "p1")]
    assert res["data"]["plan"]["status"] == "READY" and "task" not in res["data"]


def test_plan_already_at_target_is_not_patched(fake, monkeypatch):
    desired = MgmtComponentsUpgradeClient.desired_state(RELEASE)["spec"]["desiredSoftware"]
    plan = {"id": "p1", "spec": {"desiredSoftware": desired}}
    monkeypatch.setattr(fake, "list_plans", lambda: [plan])
    res = mod.configure_plan()
    assert res["changed"] is False and "already targets" in res["comment"]
    mod.full_upgrade()
    assert not [c for c in fake.calls if c[0] == "plan"] and ("apply", "s") in fake.calls


def test_plan_id_is_threaded_through(fake, monkeypatch):
    monkeypatch.setattr(fake, "list_plans", lambda: [{"id": "p1"}, {"id": "p2"}])
    res = mod.validate_ready(plan_id="p2")
    assert res["data"]["plan_id"] == "p2"
    assert not any("upgrade plans" in w for w in res["data"]["warnings"])
    mod.full_upgrade(plan_id="p2")
    assert ("plan", "p2", "9.1.0") in fake.calls and ("apply", "s") in fake.calls
    assert any("2 upgrade plans" in w for w in mod.validate_ready()["data"]["warnings"])


def test_report(fake):
    res = mod.report()
    assert res["changed"] is False
    assert res["data"]["available_versions"] == ["9.1.0"]
    assert len(res["data"]["components"]) == 3


# ---- per-component steps -------------------------------------------------------------------------


def _steps(fake):
    return [c for c in fake.calls if c[0] in ("precheck", "apply")]


def test_component_validate_precheck_upgrade_report_touch_only_that_component(fake):
    assert mod.validate_component("VSP")["changed"] is False
    assert mod.precheck_component("VSP", scope_wait_seconds=0)["changed"] is True
    assert mod.upgrade_component("VSP")["changed"] is True
    assert _steps(fake) == [("precheck", "v"), ("apply", "v")]


def test_component_report_fails_until_the_component_reaches_target(fake):
    with pytest.raises(Exception, match="not at 9.1.0 after the upgrade.*vsp is 1.0"):
        mod.report_component("VSP")
    fake.inventory[1]["currentVersion"] = "2.0"
    res = mod.report_component("VSP")
    assert res["changed"] is False and "is at 9.1.0" in res["comment"]


def test_component_report_in_test_mode_does_not_fail(fake):
    assert mod.report_component("VSP", dry_run=True)["success"] is True


def test_component_steps_are_noops_when_already_at_target(fake):
    fake.inventory[1]["currentVersion"] = "2.0"
    for step in (mod.validate_component, mod.precheck_component, mod.upgrade_component):
        res = step("VSP")
        assert res["changed"] is False and "already at" in res["comment"]
    assert _steps(fake) == []


def test_not_deployed_component_is_skipped_with_an_accurate_message(fake):
    for step in (
        mod.validate_component,
        mod.precheck_component,
        mod.upgrade_component,
        mod.report_component,
    ):
        res = step("VCFA")
        assert res["changed"] is False and "not deployed" in res["comment"]
    assert _steps(fake) == []


def test_component_dry_run_submits_nothing(fake):
    assert mod.precheck_component("VSP", dry_run=True)["changed"] is True
    assert mod.upgrade_component("VSP", dry_run=True)["changed"] is True
    assert _steps(fake) == []


def test_component_blocked_by_plan_status_fails_validate_and_submits_nothing(fake):
    fake.plan_status = {"v": {"status": "INELIGIBLE", "dependsOn": ["OPS"]}}
    with pytest.raises(Exception, match="not ready.*INELIGIBLE.*depends on OPS"):
        mod.validate_component("VSP")
    with pytest.raises(Exception, match="not ready"):
        mod.precheck_component("VSP", scope_wait_seconds=0)
    assert _steps(fake) == []


def test_component_steps_refuse_while_tasks_are_running(fake):
    fake.busy = [{"resourceType": "OPS", "type": "APPLY"}]
    for step in (mod.precheck_component, mod.upgrade_component):
        with pytest.raises(Exception, match="already running"):
            step("VSP", scope_wait_seconds=0)
    assert _steps(fake) == []


def test_component_precheck_aborts_when_scope_is_wider_than_the_component(fake):
    fake.scope_error = RuntimeError("scoping not honored")
    with pytest.raises(RuntimeError, match="scoping not honored"):
        mod.precheck_component("VSP", scope_wait_seconds=0)
    assert _steps(fake) == [("precheck", "v")]  # never reaches an apply


# ---- failure messages ------------------------------------------------------------------------------

DISK_ISSUE = {
    "source": "Management VCF Services Platform",
    "severity": "ERROR",
    "check": "Disk space",
    "message": "Only 3 GB free",
    "resolution": "Free 10 GB",
}


def test_failed_precheck_returns_the_component_the_step_and_every_problem(fake):
    fake.plan_status = {
        "v": {
            "status": "ELIGIBLE",
            "messages": [
                {"level": "ERROR", "message": {"localizedMessage": "NTP is out of sync"}},
                {"level": "INFO", "message": {"defaultMessage": "fine"}},
            ],
        }
    }
    fake.wait_errors = {
        "pre-v": FleetLcmError(
            "Task pre-v ended with status FAILED", details=[DISK_ISSUE], task_status="FAILED"
        )
    }
    with pytest.raises(FleetLcmError) as exc:
        mod.precheck_component("VSP", scope_wait_seconds=0)
    msg = str(exc.value)
    assert msg.startswith(
        "Management VCF Services Platform precheck failed (task pre-v, status FAILED):"
    )
    assert "Disk space: Only 3 GB free -> Free 10 GB" in msg and "NTP is out of sync" in msg
    assert "fine" not in msg
    assert [d["message"] for d in exc.value.details] == ["Only 3 GB free", "NTP is out of sync"]
    assert _steps(fake) == [("precheck", "v")]  # no apply after a failed precheck


def test_failed_upgrade_is_reported_as_an_upgrade_failure(fake):
    fake.wait_errors = {
        "apply-v": FleetLcmError(
            "x", details=[{**DISK_ISSUE, "message": "VM reconfigure failed"}], task_status="FAILED"
        )
    }
    with pytest.raises(
        FleetLcmError, match=r"(?s)upgrade failed \(task apply-v.*VM reconfigure failed"
    ):
        mod.upgrade_component("VSP")


def test_failure_without_any_details_still_carries_the_original_text(fake):
    fake.wait_errors = {
        "pre-v": FleetLcmError("the appliance gave no details", task_status="FAILED")
    }
    with pytest.raises(FleetLcmError, match=r"(?s)precheck failed.*the appliance gave no details"):
        mod.precheck_component("VSP", scope_wait_seconds=0)


def test_a_timeout_passes_through_unchanged(fake):
    timeout = FleetLcmError(
        "Task pre-v still RUNNING after 3600s. The wait timed out; it may still be running"
    )
    fake.wait_errors = {"pre-v": timeout}
    with pytest.raises(FleetLcmError) as exc:
        mod.precheck_component("VSP", scope_wait_seconds=0)
    assert exc.value is timeout


def test_plan_wide_apply_names_the_failed_component_too(fake):
    fake.wait_errors = {
        "pre-s": FleetLcmError(
            "x", details=[{**DISK_ISSUE, "source": "SDDC"}], task_status="FAILED"
        )
    }
    with pytest.raises(
        FleetLcmError, match=r"(?s)SDDC Lifecycle Mgmt .* precheck failed .*Only 3 GB free"
    ):
        mod.apply_upgrade()
    assert _steps(fake) == [("precheck", "s")]


# ---- select the latest version first ---------------------------------------------------------------


def _current_plan(fake, monkeypatch, version="9.1.0"):
    """A plan that already targets the release."""
    desired = MgmtComponentsUpgradeClient.desired_state(RELEASE)["spec"]["desiredSoftware"]
    plan = {
        "id": "p1",
        "status": "READY",
        "spec": {"desiredSoftware": {**desired, "version": version}},
    }
    monkeypatch.setattr(fake, "list_plans", lambda: [plan])


def test_select_latest_version_patches_a_stale_plan_and_waits_for_it_to_be_ready(fake):
    res = mod.select_latest_version()
    assert fake.calls == [("plan", "p1", "9.1.0"), ("plan-ready", "p1")]
    assert res["changed"] is True and "Latest version 9.1.0 selected on plan p1" in res["comment"]
    assert res["data"]["already_selected"] is False and res["data"]["plan"]["status"] == "READY"
    assert res["data"]["components"] == ["VCF_FLEET_DEPOT", "VSP", "VCF_SDDC_LCM"]


def test_it_reports_the_version_it_replaced(fake, monkeypatch):
    plan = {"id": "p1", "spec": {"desiredSoftware": {"version": "9.0.0", "components": []}}}
    monkeypatch.setattr(fake, "list_plans", lambda: [plan])
    res = mod.select_latest_version()
    assert res["data"]["previous_version"] == "9.0.0" and "(was 9.0.0)" in res["comment"]


def test_it_reselects_even_when_the_plan_already_targets_the_release(fake, monkeypatch):
    """Like the script and the UI: always submit the selection, not only when something differs."""
    _current_plan(fake, monkeypatch)
    res = mod.select_latest_version()
    assert fake.calls == [("plan", "p1", "9.1.0"), ("plan-ready", "p1")]
    assert res["changed"] is False and "re-selected" in res["comment"]


def test_force_false_leaves_an_up_to_date_plan_alone(fake, monkeypatch):
    _current_plan(fake, monkeypatch)
    res = mod.select_latest_version(force=False)
    assert fake.calls == [] and res["changed"] is False and "already selected" in res["comment"]
    assert mod.select_latest_version(force="false")["changed"] is False  # pillar strings work too


def test_a_refused_redundant_reselect_is_not_fatal_when_the_plan_already_targets_it(
    fake, monkeypatch
):
    _current_plan(fake, monkeypatch)

    def refuse(plan_id, desired):
        raise FleetLcmError("HTTP 409: nothing to change", status_code=409)

    monkeypatch.setattr(fake, "set_desired_state", refuse)
    res = mod.select_latest_version()
    assert (
        res["success"] is True and res["changed"] is False and "already selected" in res["comment"]
    )


def test_a_refused_selection_is_fatal_when_the_plan_does_not_target_it(fake, monkeypatch):
    def refuse(plan_id, desired):
        raise FleetLcmError("HTTP 403: role not authorized", status_code=403)

    monkeypatch.setattr(fake, "set_desired_state", refuse)
    with pytest.raises(FleetLcmError, match="403"):
        mod.select_latest_version()


def test_server_errors_are_never_swallowed(fake, monkeypatch):
    _current_plan(fake, monkeypatch)

    def broken(plan_id, desired):
        raise FleetLcmError("HTTP 500", status_code=500)

    monkeypatch.setattr(fake, "set_desired_state", broken)
    with pytest.raises(FleetLcmError, match="500"):
        mod.select_latest_version()


def test_select_latest_version_dry_run_submits_nothing(fake, monkeypatch):
    res = mod.select_latest_version(dry_run=True)
    assert res["changed"] is True and "would be selected" in res["comment"] and fake.calls == []
    _current_plan(fake, monkeypatch)
    res = mod.select_latest_version(dry_run=True)
    assert (
        res["changed"] is False and "would be re-submitted" in res["comment"] and fake.calls == []
    )


def test_a_pinned_target_version_is_selected_instead_of_the_latest(fake):
    with pytest.raises(FleetLcmError, match="not available"):
        mod.select_latest_version(target_version="8.0")
    assert fake.calls == []


def test_plan_id_is_honoured_and_a_choice_between_plans_is_reported(fake, monkeypatch):
    monkeypatch.setattr(fake, "list_plans", lambda: [{"id": "p1"}, {"id": "p2"}])
    res = mod.select_latest_version(plan_id="p2")
    assert res["data"]["plan_id"] == "p2" and ("plan", "p2", "9.1.0") in fake.calls
    res = mod.select_latest_version()
    assert any("2 upgrade plans" in w for w in res["data"]["warnings"])


# ---- select the latest version: what is sent ------------------------------------------------------


def _types(desired):
    return [c["type"] for c in desired["spec"]["desiredSoftware"]["components"]]


def _plan_with(fake, monkeypatch, components, version="9.0.0"):
    plan = {
        "id": "p1",
        "status": "READY",
        "spec": {"desiredSoftware": {"version": version, "components": components}},
    }
    monkeypatch.setattr(fake, "list_plans", lambda: [plan])


def test_components_already_on_the_plan_are_kept_at_the_plans_version(fake, monkeypatch):
    _plan_with(
        fake,
        monkeypatch,
        [{"type": "VSP", "version": "1.0"}, {"type": "VCF_FLEET_LCM", "version": "9.1.2.0.379"}],
    )
    res = mod.select_latest_version()
    assert _types(fake.patches[0]) == ["VCF_FLEET_DEPOT", "VSP", "VCF_SDDC_LCM", "VCF_FLEET_LCM"]
    assert res["data"]["components"][-1] == "VCF_FLEET_LCM"


def test_the_inventory_is_not_a_source_for_the_selection(fake):
    fake.inventory.append(
        {"id": "x", "componentType": "VCF_FLEET_LCM", "currentVersion": "9.1.2.0.379"}
    )
    mod.select_latest_version()
    assert "VCF_FLEET_LCM" not in _types(fake.patches[0])


def test_the_result_lists_target_version_in_plan_and_the_new_target(fake, monkeypatch):
    _plan_with(
        fake,
        monkeypatch,
        [{"type": "VSP", "version": "1.0"}, {"type": "VCF_FLEET_LCM", "version": "9.1.2.0.379"}],
    )
    versions = {
        v["type"]: (v["from"], v["to"]) for v in mod.select_latest_version()["data"]["versions"]
    }
    assert versions["VSP"] == ("1.0", "2.0")  # updated to the release's highest
    assert versions["VCF_SDDC_LCM"] == (None, "9.1.0")  # new in this release
    assert versions["VCF_FLEET_LCM"] == ("9.1.2.0.379", "9.1.2.0.379")  # kept


def test_include_existing_false_sends_only_the_release_components(fake, monkeypatch):
    _plan_with(fake, monkeypatch, [{"type": "VCF_FLEET_LCM", "version": "1"}])
    mod.select_latest_version(include_existing=False)
    assert "VCF_FLEET_LCM" not in _types(fake.patches[0])


def test_a_403_for_the_extra_types_falls_back_to_the_release_components_only(fake, monkeypatch):
    _plan_with(fake, monkeypatch, [{"type": "VCF_SERVICE_VSAN_BACKEND", "version": "1"}])
    fake.patch_errors = (
        FleetLcmError("403 role not authorized for VCF_SERVICE_VSAN_BACKEND", status_code=403),
    )
    res = mod.select_latest_version()
    assert len(fake.patches) == 2
    assert "VCF_SERVICE_VSAN_BACKEND" in _types(
        fake.patches[0]
    ) and "VCF_SERVICE_VSAN_BACKEND" not in _types(fake.patches[1])
    assert res["data"]["fallback_release_only"] == ["VCF_SERVICE_VSAN_BACKEND"]
    assert (
        "refused VCF_SERVICE_VSAN_BACKEND, so only the release's components were listed"
        in res["comment"]
    )
    assert fake.calls == [("plan", "p1", "9.1.0"), ("plan-ready", "p1")]


def test_a_403_with_nothing_extra_to_drop_is_a_real_failure(fake):
    fake.patch_errors = (FleetLcmError("403", status_code=403),)
    with pytest.raises(FleetLcmError, match="403"):
        mod.select_latest_version()
    assert len(fake.patches) == 1


def test_other_errors_do_not_trigger_the_fallback(fake, monkeypatch):
    _plan_with(fake, monkeypatch, [{"type": "EXTRA", "version": "1"}])
    fake.patch_errors = (FleetLcmError("500", status_code=500),)
    with pytest.raises(FleetLcmError, match="500"):
        mod.select_latest_version()
    assert len(fake.patches) == 1
