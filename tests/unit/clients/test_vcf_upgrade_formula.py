"""Compile and execute formula requisites with Salt and stubbed upgrade operations."""

from copy import deepcopy
from itertools import pairwise
from pathlib import Path
from unittest.mock import Mock

import pytest
import salt.config
import salt.state

from saltext.vcf.states import vcf_upgrade as states

COMPONENTS = {
    "SDDC_MANAGER": "sddc-manager",
    "HCX": "hcx",
    "NSX_T_MANAGER": "nsx-manager",
    "VCENTER": "vcenter",
    "HOST": "host",
    "NSX_EDGE": "nsx-edge",
}
RELEASE_ID = "vcf-upgrade-domain-release"
UPGRADE_FUNCTIONS = (
    "domain_release_prepared",
    "component_validated",
    "component_prechecked",
    "component_upgraded",
    "component_reported",
    "host_image_imported",
    "host_clusters_upgraded",
)


@pytest.fixture
def formula(tmp_path):
    """Use the real Salt renderer, include handling, extensions, and compiler."""
    highstates = []

    def render(sls, sequence, *, test=False, options=None):
        opts = deepcopy(salt.config.DEFAULT_MINION_OPTS)
        opts.update(
            id="formula-test",
            file_client="local",
            local=True,
            grains={},
            cachedir=str(tmp_path),
            sock_dir=str(tmp_path),
            pki_dir=str(tmp_path),
            extension_modules=str(tmp_path / "extensions"),
            file_roots={"base": [str(Path(__file__).resolve().parents[3] / "vcf-infra")]},
            pillar_roots={"base": []},
            saltenv="base",
            test=test,
        )
        pillar = {
            "saltext.vcf": {
                "vcf_upgrade": {
                    "domain_name": "workload",
                    "target_release": "9.0.0.0",
                    "sequence": sequence,
                    "options": options or {},
                }
            }
        }
        highstate = salt.state.HighState(opts, initial_pillar=pillar)
        highstates.append(highstate)
        high, errors = highstate.render_highstate({"base": [sls]})
        assert errors == []
        high, errors = highstate.state.reconcile_extend(high)
        assert errors == []
        assert highstate.state.verify_high(high) == []
        chunks, errors = highstate.state.compile_high_data(high)
        assert errors == []
        return highstate.state, high, chunks

    yield render
    for highstate in highstates:
        highstate.destroy()


def component(component_type, **kwargs):
    return {
        "type": component_type,
        "target_version": "9.0.0-123",
        "schedule_for_later": False,
        **kwargs,
    }


def ancestors(engine, state_id):
    dag = engine.dependency_dag.dag
    tag = next(tag for tag, node in dag.nodes.items() if node["chunk"]["__id__"] == state_id)
    seen = set()
    pending = [tag]
    while pending:
        for edge in dag.in_edges(pending.pop()):
            parent = edge[0]
            if parent not in seen:
                seen.add(parent)
                pending.append(parent)
    return {dag.nodes[parent]["chunk"]["__id__"] for parent in seen}


def execute(engine, high, *, fail=None):
    """Keep Salt's requisite handling; replace API-facing state functions only."""
    called = []

    def operation(name, **kwargs):
        called.append(name)
        return {"name": name, "changes": {}, "result": name != fail, "comment": "stub"}

    for function in UPGRADE_FUNCTIONS:
        engine.states[f"vcf_upgrade.{function}"] = operation
    engine.states["event.send"] = lambda name, **kwargs: {
        "name": name,
        "changes": {},
        "result": True,
        "comment": "event",
    }
    result = engine.call_high(high)
    assert isinstance(result, dict), result
    return called, {row["__id__"]: row for row in result.values()}


def host_stages(chunks):
    return {
        chunk["fun"]: chunk
        for chunk in chunks
        if chunk["state"] == "vcf_upgrade" and chunk["__id__"] != RELEASE_ID
    }


HOST_STAGES = {
    "component_validated",
    "component_prechecked",
    "component_upgraded",
    "component_reported",
}


@pytest.mark.parametrize(
    "options", [{"cluster_name": "c2"}, {"cluster_id": "id-1", "cluster_name": "c2"}]
)
def test_host_selectors_reach_every_host_stage(formula, options):
    _, _, chunks = formula("vcf-upgrade.host", [component("HOST", options=options)])
    stages = host_stages(chunks)
    assert set(stages) == HOST_STAGES | {"host_image_imported"}
    assert all(chunk["options"] == options for chunk in stages.values())


def test_cluster_selectors_replace_entry_selectors(formula):
    entry = component(
        "HOST",
        options={"cluster_id": "id-1", "personality_id": "generic"},
        clusters=[{"cluster_name": "c2", "personality_name": "custom"}],
    )
    _, _, chunks = formula("vcf-upgrade.host", [entry])
    stages = host_stages(chunks)
    assert set(stages) == HOST_STAGES
    expected = {"cluster_name": "c2", "personality_name": "custom"}
    assert all(chunk["options"] == expected for chunk in stages.values())


@pytest.mark.parametrize("selector", [{"personality_name": "existing"}, {"personality_id": "p1"}])
def test_existing_host_personality_skips_image_import(formula, selector):
    options = {"cluster_name": "c1", **selector}
    _, _, chunks = formula("vcf-upgrade.host", [component("HOST", options=options)])
    stages = host_stages(chunks)
    assert set(stages) == HOST_STAGES
    assert all(chunk["options"] == options for chunk in stages.values())
    assert all("host_image" not in chunk for chunk in stages.values())


def test_shared_personality_option_skips_image_import(formula):
    _, _, chunks = formula(
        "vcf-upgrade.host",
        [component("HOST", options={"cluster_id": "c1"})],
        options={"personality_name": "shared"},
    )
    assert set(host_stages(chunks)) == HOST_STAGES


@pytest.mark.parametrize("ctype,slug", list(COMPONENTS.items())[1:])
def test_standalone_components_require_preparation_before_all_work(formula, ctype, slug):
    engine, _, chunks = formula(f"vcf-upgrade.{slug}", [component(ctype)])
    assert sum(chunk["__id__"] == RELEASE_ID for chunk in chunks) == 1
    for chunk in chunks:
        if chunk["state"] == "vcf_upgrade" and chunk["__id__"] != RELEASE_ID:
            assert RELEASE_ID in ancestors(engine, chunk["__id__"])
    assert RELEASE_ID in ancestors(engine, f"vcf-upgrade-{slug}-gate")


def test_explicit_host_clusters_share_one_preparation_before_images(formula):
    engine, _, chunks = formula(
        "vcf-upgrade.host",
        [component("HOST", clusters=[{"cluster_id": "cluster-1"}, {"cluster_id": "cluster-2"}])],
    )
    assert sum(chunk["__id__"] == RELEASE_ID for chunk in chunks) == 1
    images = [chunk for chunk in chunks if chunk["fun"] == "host_image_imported"]
    assert len(images) == 2
    for image in images:
        assert RELEASE_ID in ancestors(engine, image["__id__"])


def test_host_cluster_names_with_yaml_punctuation_preserve_selectors_and_order(formula):
    names = ["Cluster #2", "Cluster: 'east'"]
    engine, _, chunks = formula(
        "vcf-upgrade.host",
        [component("HOST", clusters=[{"cluster_name": name} for name in names])],
    )
    images = [chunk for chunk in chunks if chunk["fun"] == "host_image_imported"]
    assert [image["options"]["cluster_name"] for image in images] == names
    (first_report,) = [
        chunk["__id__"]
        for chunk in chunks
        if chunk["fun"] == "component_reported" and chunk["options"]["cluster_name"] == names[0]
    ]
    assert first_report in ancestors(engine, images[1]["__id__"])


@pytest.mark.parametrize("ctype,slug", list(COMPONENTS.items())[1:])
@pytest.mark.parametrize("configured", [False, True])
def test_unconfigured_or_disabled_standalone_components_do_not_prepare(
    formula, ctype, slug, configured
):
    sequence = [component(ctype, enabled=False)] if configured else []
    engine, _, chunks = formula(f"vcf-upgrade.{slug}", sequence)
    assert all(chunk["__id__"] != RELEASE_ID for chunk in chunks)
    assert all(chunk["state"] != "vcf_upgrade" for chunk in chunks)
    assert not ancestors(engine, f"vcf-upgrade-{slug}-gate")


def test_standalone_sddc_manager_remains_independent(formula):
    engine, _, chunks = formula("vcf-upgrade.sddc-manager", [component("SDDC_MANAGER")])
    assert all(chunk["__id__"] != RELEASE_ID for chunk in chunks)
    assert not ancestors(engine, "vcf-upgrade-sddc-manager-gate")


@pytest.mark.parametrize(
    "sequence",
    [
        [component(ctype) for ctype in COMPONENTS],
        [component("NSX_T_MANAGER"), component("VCENTER")],
        [component("SDDC_MANAGER")],
        [component("SDDC_MANAGER", enabled=False), component("VCENTER")],
    ],
)
def test_full_workflow_prepares_once_after_sddc_manager_and_before_dependents(formula, sequence):
    engine, _, chunks = formula("vcf-upgrade.vcf-upgrade", sequence)
    assert sum(chunk["__id__"] == RELEASE_ID for chunk in chunks) == 1
    sddc_states = {
        chunk["__id__"] for chunk in chunks if chunk["__sls__"] == "vcf-upgrade.sddc-manager"
    }
    assert sddc_states <= ancestors(engine, RELEASE_ID)
    for chunk in chunks:
        if (
            chunk["state"] == "vcf_upgrade"
            and chunk["__id__"] != RELEASE_ID
            and chunk["__sls__"] != "vcf-upgrade.sddc-manager"
        ):
            assert RELEASE_ID in ancestors(engine, chunk["__id__"])
    order = list(COMPONENTS.values())
    for slug in order[1:]:
        assert RELEASE_ID in ancestors(engine, f"vcf-upgrade-{slug}-gate")
    for previous, current in pairwise(order):
        previous_states = {
            chunk["__id__"] for chunk in chunks if chunk["__sls__"] == f"vcf-upgrade.{previous}"
        }
        assert previous_states <= ancestors(engine, f"vcf-upgrade-{current}-gate")


@pytest.mark.parametrize("full", [False, True])
def test_preparation_failure_blocks_all_dependent_operations(formula, full):
    sequence = [component(ctype) for ctype in COMPONENTS] if full else [component("VCENTER")]
    engine, high, _ = formula(
        "vcf-upgrade.vcf-upgrade" if full else "vcf-upgrade.vcenter", sequence
    )
    called, result = execute(engine, high, fail=RELEASE_ID)
    assert RELEASE_ID in called
    assert all(
        name == RELEASE_ID or name.startswith("vcf-upgrade-sddc-manager-") for name in called
    )
    assert result["vcf-upgrade-vcenter-precheck"]["result"] is False
    assert result["vcf-upgrade-vcenter-upgrade"]["result"] is False


def test_sddc_manager_failure_blocks_preparation_and_components(formula):
    engine, high, _ = formula("vcf-upgrade.vcf-upgrade", [component(ctype) for ctype in COMPONENTS])
    called, result = execute(engine, high, fail="vcf-upgrade-sddc-manager-upgrade")
    assert RELEASE_ID not in called
    assert result[RELEASE_ID]["result"] is False
    assert all(name.startswith("vcf-upgrade-sddc-manager-") for name in called)


def test_unchanged_preparation_allows_component_execution(formula):
    engine, high, _ = formula("vcf-upgrade.vcenter", [component("VCENTER")])
    called, result = execute(engine, high)
    assert called[0] == RELEASE_ID
    assert called.count(RELEASE_ID) == 1
    assert result[RELEASE_ID]["changes"] == {}
    assert result["vcf-upgrade-vcenter-report"]["result"] is True


def test_test_mode_passes_dry_run_to_preparation_and_component_operations(formula, monkeypatch):
    engine, high, _ = formula("vcf-upgrade.vcenter", [component("VCENTER")], test=True)
    execution = Mock(return_value={"changed": True, "comment": "would change", "data": {}})
    monkeypatch.setattr(states, "__opts__", {"test": True}, raising=False)
    monkeypatch.setattr(
        states,
        "__salt__",
        {
            "vcf_upgrade.prepare_domain_release": execution,
            "vcf_upgrade.run": execution,
        },
        raising=False,
    )
    for function in UPGRADE_FUNCTIONS:
        engine.states[f"vcf_upgrade.{function}"] = getattr(states, function)
    engine.states["event.send"] = lambda name, **kwargs: {
        "name": name,
        "changes": {},
        "result": True,
        "comment": "event",
    }
    result = engine.call_high(high)
    assert isinstance(result, dict), result
    assert execution.call_count == 5
    assert all(call.kwargs["dry_run"] is True for call in execution.call_args_list)
    assert all(row["result"] is not False for row in result.values())


def test_domain_release_remains_independently_callable(formula):
    engine, _, chunks = formula("vcf-upgrade.domain-release", [])
    assert [chunk["__id__"] for chunk in chunks] == [RELEASE_ID]
    assert not ancestors(engine, RELEASE_ID)
