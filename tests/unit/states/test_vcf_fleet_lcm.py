"""Tests for states.vcf_fleet_lcm."""

import pytest

from saltext.vcf.states import vcf_fleet_lcm as st

STATES = {
    "ready_validated": "validate_ready",
    "plan_configured": "configure_plan",
    "upgrade_applied": "apply_upgrade",
    "full_upgrade": "full_upgrade",
    "depot_synced": "sync_depot_metadata",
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
        st, "__salt__", {f"vcf_fleet_lcm.{f}": make(f) for f in STATES.values()}, raising=False
    )
    monkeypatch.setattr(st, "__opts__", {"test": False}, raising=False)
    return seen


def test_virtual():
    assert st.__virtual__() == "vcf_fleet_lcm"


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

    monkeypatch.setattr(st, "__salt__", {"vcf_fleet_lcm.report": boom}, raising=False)
    monkeypatch.setattr(st, "__opts__", {"test": False}, raising=False)
    ret = st.reported("n")
    assert ret["result"] is False and "bad" in ret["comment"]


# ---- progress events -------------------------------------------------------------------------------


@pytest.fixture
def events(monkeypatch):
    sent = []
    monkeypatch.setattr(st, "__opts__", {"test": False}, raising=False)
    monkeypatch.setattr(
        st,
        "__salt__",
        {
            "vcf_fleet_lcm.apply_upgrade": lambda **_k: {
                "success": True,
                "comment": "upgrade done",
                "changed": True,
                "changes": {"x": 1},
                "data": {
                    "current_version": "9.1.1",
                    "target_version": "9.1.2",
                    "task": {"task_id": "t1", "status": "SUCCEEDED", "task": {"big": "x" * 3000}},
                    "available_versions": ["9.1.2"],
                },
            },
            "event.send": lambda tag, data=None: sent.append((tag, data)),
        },
        raising=False,
    )
    return sent


def test_each_step_sends_start_and_end_events_to_the_master(events):
    ret = st.upgrade_applied("fleet-lcm-upgrade-applied", host="h")
    assert ret["result"] is True
    assert [e[0] for e in events] == [
        "vcf/fleet-lcm-upgrade/upgrade/start",
        "vcf/fleet-lcm-upgrade/upgrade/end",
    ]
    start, end = events[0][1], events[1][1]
    assert (
        start["workflow"] == "fleet-lcm-upgrade"
        and start["state_id"] == "fleet-lcm-upgrade-applied"
    )
    assert start["component_type"] == "VCF_FLEET_LCM" and start["step"] == "upgrade"
    assert end["result"] is True and end["comment"] == "upgrade done"
    # only the versions and the task outcome are sent, not the whole task response
    assert end["data"] == {
        "current_version": "9.1.1",
        "target_version": "9.1.2",
        "task": {"task_id": "t1", "status": "SUCCEEDED"},
    }


@pytest.mark.parametrize(
    "state,step",
    [
        ("ready_validated", "ready"),
        ("plan_configured", "plan"),
        ("upgrade_applied", "upgrade"),
        ("full_upgrade", "full-upgrade"),
        ("depot_synced", "depot-sync"),
        ("reported", "report"),
    ],
)
def test_step_names_in_the_event_tags(calls, monkeypatch, state, step):
    sent = []
    funcs = dict(st.__salt__)
    funcs["event.send"] = lambda tag, data=None: sent.append(tag)
    monkeypatch.setattr(st, "__salt__", funcs, raising=False)
    getattr(st, state)("n", host="h")
    assert sent == [f"vcf/fleet-lcm-upgrade/{step}/start", f"vcf/fleet-lcm-upgrade/{step}/end"]


def test_no_events_in_test_mode_or_when_disabled(events, monkeypatch):
    st.upgrade_applied("n", events=False)
    assert events == []
    monkeypatch.setattr(st, "__opts__", {"test": True}, raising=False)
    st.upgrade_applied("n")
    assert events == []
