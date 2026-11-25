"""Tests for modules.vcf_fleet_lcm."""

import pytest

from saltext.vcf.modules import vcf_fleet_lcm as mod


class FakeClient:
    def __init__(self, system):
        self.system = system
        self.submitted = []

    def get_system(self):
        return self.system

    available_versions = staticmethod(lambda s: ["9.1.0"])
    current_version = staticmethod(lambda s: s.get("currentVersion"))

    def select_target_version(self, system, requested=None):
        return requested or "9.1.0"

    def configure_plan(self, target):
        self.submitted.append(("plan", target))
        return "p1"

    def apply_upgrade(self, target):
        self.submitted.append(("apply", target))
        return "a1"

    def sync_depot_metadata(self):
        self.submitted.append(("sync", None))
        return "s1"

    def wait_for_task(self, task_id, *_a):
        return {"task_id": task_id, "status": "SUCCEEDED"}


@pytest.fixture
def fake(monkeypatch):
    client = FakeClient({"currentVersion": "9.0.0"})
    monkeypatch.setattr(mod, "_client", lambda **_k: client)
    return client


def test_virtual():
    assert mod.__virtual__() == "vcf_fleet_lcm"


def test_missing_host_fails(monkeypatch):
    monkeypatch.setattr(mod, "__salt__", {"pillar.get": lambda *a, **k: {}}, raising=False)
    with pytest.raises(Exception, match="host"):
        mod._client()
    with pytest.raises(Exception, match="ops_host"):
        mod._client(host="flt.example")


def test_full_upgrade_submits_plan_then_apply(fake):
    res = mod.full_upgrade()
    assert fake.submitted == [("plan", "9.1.0"), ("apply", "9.1.0")]
    assert res["changed"] and res["data"]["apply"]["task"]["status"] == "SUCCEEDED"


def test_dry_run_submits_nothing(fake):
    assert mod.apply_upgrade(dry_run=True)["changed"] is True
    assert fake.submitted == []


def test_already_at_target_is_noop(fake):
    fake.system = {"currentVersion": "9.1.0"}
    res = mod.apply_upgrade()
    assert res["changed"] is False and fake.submitted == []


def test_upgraded_system_no_longer_listing_its_target_is_still_a_noop(fake):
    fake.system = {"currentVersion": "9.1.0"}
    fake.available_versions = staticmethod(lambda s: [])

    def no_target(system, requested=None):
        raise AssertionError("target selection must not run when already at target")

    fake.select_target_version = no_target
    for call in (mod.validate_ready, mod.configure_plan, mod.apply_upgrade, mod.full_upgrade):
        res = call(target_version="9.1.0") if call is not mod.full_upgrade else call("9.1.0")
        assert res["changed"] is False
    assert fake.submitted == []


def test_sync_depot_metadata_waits_for_task(fake):
    res = mod.sync_depot_metadata()
    assert fake.submitted == [("sync", None)]
    assert res["changed"] and res["data"]["task"] == {"task_id": "s1", "status": "SUCCEEDED"}


def test_sync_depot_metadata_dry_run_submits_nothing(fake):
    assert mod.sync_depot_metadata(dry_run=True)["changed"] is True
    assert fake.submitted == []


# ---- no target versions: already updated -----------------------------------------------------------


@pytest.fixture
def no_targets(fake, monkeypatch):
    monkeypatch.setattr(fake, "available_versions", lambda s: [])
    return fake


def test_no_target_versions_means_already_updated_and_the_chain_moves_on(no_targets):
    ready = mod.validate_ready()
    assert ready["success"] is True and ready["changed"] is False
    assert "considered already updated (current version 9.0.0)" in ready["comment"]
    assert ready["data"]["up_to_date"] is True and ready["data"]["target_version"] is None
    for step in (mod.configure_plan, mod.apply_upgrade):
        res = step()
        assert (
            res["success"] is True
            and res["changed"] is False
            and "already updated" in res["comment"]
        )
    assert no_targets.submitted == []


def test_full_upgrade_does_nothing_when_there_are_no_target_versions(no_targets):
    res = mod.full_upgrade()
    assert res["success"] is True and res["changed"] is False
    assert res["data"]["ready"]["up_to_date"] is True and no_targets.submitted == []


def test_dry_run_with_no_target_versions_changes_nothing(no_targets):
    assert mod.configure_plan(dry_run=True)["changed"] is False


def test_an_explicit_target_version_is_still_used_when_none_are_listed(no_targets):
    """Only the 'nothing listed and nothing requested' case counts as updated."""
    res = mod.configure_plan(target_version="9.1.2")
    assert res["changed"] is True and no_targets.submitted == [("plan", "9.1.2")]
