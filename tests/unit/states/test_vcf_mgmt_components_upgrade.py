"""Tests for states.vcf_mgmt_components_upgrade."""

import pytest

from saltext.vcf.clients.fleet_lcm import FleetLcmError
from saltext.vcf.states import vcf_mgmt_components_upgrade as st

STATES = {
    "ready_validated": "validate_ready",
    "plan_configured": "configure_plan",
    "latest_version_selected": "select_latest_version",
    "component_validated": "validate_component",
    "component_prechecked": "precheck_component",
    "component_upgraded": "upgrade_component",
    "component_reported": "report_component",
    "upgrade_applied": "apply_upgrade",
    "full_upgrade": "full_upgrade",
    "reported": "report",
}


@pytest.fixture
def calls(monkeypatch):
    seen = []

    def make(func):
        def _fn(**kwargs):
            seen.append((func, kwargs))
            return {"success": True, "comment": "ok", "changed": True, "changes": {"x": 1}}

        return _fn

    monkeypatch.setattr(
        st,
        "__salt__",
        {f"vcf_mgmt_components_upgrade.{f}": make(f) for f in STATES.values()},
        raising=False,
    )
    monkeypatch.setattr(st, "__opts__", {"test": False}, raising=False)
    return seen


def test_virtual():
    assert st.__virtual__() == "vcf_mgmt_components_upgrade"


@pytest.mark.parametrize("state,func", STATES.items())
def test_state_calls_module(calls, state, func):
    ret = getattr(st, state)("n", host="h")
    assert ret["result"] is True and ret["changes"] == {"x": 1}
    assert calls[0][0] == func


def test_test_mode_returns_none_and_passes_dry_run(calls, monkeypatch):
    monkeypatch.setattr(st, "__opts__", {"test": True}, raising=False)
    assert st.upgrade_applied("n")["result"] is None
    assert calls[0][1]["dry_run"] is True


def test_exception_fails_state(monkeypatch):
    def boom(**_k):
        raise RuntimeError("bad")

    monkeypatch.setattr(st, "__salt__", {"vcf_mgmt_components_upgrade.report": boom}, raising=False)
    monkeypatch.setattr(st, "__opts__", {"test": False}, raising=False)
    ret = st.reported("n")
    assert ret["result"] is False and "bad" in ret["comment"]


# ---- progress events -------------------------------------------------------------------------------


@pytest.fixture
def events(monkeypatch):
    sent = []
    monkeypatch.setattr(st, "__opts__", {"test": False}, raising=False)

    def module(**kwargs):
        sent.append(("module-called", None))
        return {
            "success": True,
            "comment": "ok",
            "changed": True,
            "changes": {"x": 1},
            "data": {
                "component": "VCF Operations",
                "target_version": "9.1.2.0",
                "plan_id": "p1",
                "big": "x" * 5000,
            },
        }

    monkeypatch.setattr(
        st,
        "__salt__",
        {
            "vcf_mgmt_components_upgrade.upgrade_component": module,
            "event.send": lambda tag, data=None: sent.append((tag, data)),
        },
        raising=False,
    )
    return sent


def test_each_step_sends_a_start_and_an_end_event_around_the_work(events):
    ret = st.component_upgraded("mgmt-upgrade-vcf-ops-upgrade", component_type="OPS", host="h")
    assert ret["result"] is True
    assert [e[0] for e in events] == [
        "vcf/mgmt-upgrade/ops/upgrade/start",
        "module-called",
        "vcf/mgmt-upgrade/ops/upgrade/end",
    ]
    start, end = events[0][1], events[2][1]
    assert start["state_id"] == "mgmt-upgrade-vcf-ops-upgrade" and start["phase"] == "start"
    assert (start["component_index"], start["components_total"]) == (2, 12)
    assert end["result"] is True and end["changed"] is True and end["comment"] == "ok"
    assert end["data"] == {
        "component": "VCF Operations",
        "target_version": "9.1.2.0",
        "plan_id": "p1",
    }
    assert "big" not in end["data"] and isinstance(end["duration"], float) and end["timestamp"]


def test_a_failing_step_sends_an_end_event_with_the_error(events, monkeypatch):
    def boom(**_k):
        raise RuntimeError("VSP is not ready to upgrade")

    monkeypatch.setitem(st.__salt__, "vcf_mgmt_components_upgrade.upgrade_component", boom)
    ret = st.component_upgraded("mgmt-upgrade-vsp-upgrade", component_type="VSP")
    assert ret["result"] is False
    tag, end = events[-1]
    assert tag == "vcf/mgmt-upgrade/vsp/upgrade/end"
    assert end["result"] is False and "not ready" in end["comment"] and end["component_index"] == 3


def test_plan_level_steps_use_the_all_component(events, monkeypatch):
    monkeypatch.setitem(
        st.__salt__,
        "vcf_mgmt_components_upgrade.validate_ready",
        lambda **_k: {"comment": "ready", "success": True},
    )
    st.ready_validated("mgmt-components-upgrade-ready")
    assert [e[0] for e in events] == [
        "vcf/mgmt-upgrade/all/ready/start",
        "vcf/mgmt-upgrade/all/ready/end",
    ]
    assert "component_index" not in events[0][1]


def test_no_events_in_test_mode_or_when_disabled(events, monkeypatch):
    st.component_upgraded("n", component_type="OPS", events=False)
    assert [e[0] for e in events] == ["module-called"]
    events.clear()
    monkeypatch.setattr(st, "__opts__", {"test": True}, raising=False)
    st.component_upgraded("n", component_type="OPS")
    assert [e[0] for e in events] == ["module-called"]


def test_a_failure_to_send_events_never_fails_the_state(events, monkeypatch):
    def broken(tag, data=None):
        raise OSError("master unreachable")

    monkeypatch.setitem(st.__salt__, "event.send", broken)
    ret = st.component_upgraded("n", component_type="OPS")
    assert ret["result"] is True and ret["comment"] == "ok"


def test_events_kwarg_is_not_passed_to_the_module(monkeypatch):
    got = {}
    monkeypatch.setattr(st, "__opts__", {"test": False}, raising=False)
    monkeypatch.setattr(
        st,
        "__salt__",
        {
            "vcf_mgmt_components_upgrade.validate_component": lambda **k: got.update(k)
            or {"success": True}
        },
        raising=False,
    )
    st.component_validated("n", component_type="OPS", events=False)
    assert "events" not in got and got["component_type"] == "OPS"


# ---- failure details in the state result -----------------------------------------------------------


def test_a_failed_precheck_returns_its_errors_in_comment_changes_and_event(events, monkeypatch):
    issue = {
        "severity": "ERROR",
        "check": "Disk space",
        "message": "Only 3 GB free",
        "resolution": "Free 10 GB",
    }

    def failing(**_k):
        raise FleetLcmError(
            "VCF Operations precheck failed (task t1, status FAILED):\n  - [ERROR] Disk space: Only 3 GB free",
            details=[issue],
            task_status="FAILED",
        )

    monkeypatch.setitem(st.__salt__, "vcf_mgmt_components_upgrade.precheck_component", failing)
    ret = st.component_prechecked("mgmt-upgrade-vcf-ops-precheck", component_type="OPS")
    assert ret["result"] is False
    assert "VCF Operations precheck failed" in ret["comment"] and "Only 3 GB free" in ret["comment"]
    assert ret["changes"] == {"errors": [issue]}
    tag, end = events[-1]
    assert tag == "vcf/mgmt-upgrade/ops/precheck/end"
    assert end["result"] is False and end["errors"] == [issue]


def test_selecting_the_latest_version_sends_its_own_progress_events(events, monkeypatch):
    monkeypatch.setitem(
        st.__salt__,
        "vcf_mgmt_components_upgrade.select_latest_version",
        lambda **_k: {
            "success": True,
            "changed": True,
            "comment": "Latest version 9.1.2.0 selected on plan p1",
            "data": {"plan_id": "p1", "target_version": "9.1.2.0", "components": ["OPS"]},
        },
    )
    ret = st.latest_version_selected("mgmt-components-upgrade-version-selected")
    assert ret["result"] is True
    assert [e[0] for e in events] == [
        "vcf/mgmt-upgrade/all/select-version/start",
        "vcf/mgmt-upgrade/all/select-version/end",
    ]
    assert events[1][1]["data"] == {"plan_id": "p1", "target_version": "9.1.2.0"}
