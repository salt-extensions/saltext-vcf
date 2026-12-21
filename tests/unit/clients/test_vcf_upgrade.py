"""Regression tests for API payloads, fail-closed execution and safe resume."""

import json
from contextlib import nullcontext
from copy import deepcopy
from itertools import chain
from itertools import repeat
from pathlib import Path
from unittest.mock import Mock
from unittest.mock import call

import jinja2
import pytest
import requests
import yaml

from saltext.vcf.clients import vcf_upgrade as api
from saltext.vcf.clients.vcf_upgrade_applicability import Assessment
from saltext.vcf.modules import vcf_upgrade as execution
from saltext.vcf.states import vcf_upgrade as states
from saltext.vcf.utils import vcf_upgrade_orchestrator as orchestration
from saltext.vcf.utils import vcf_upgrade_transport as transport

ERROR = transport.CommandExecutionError


@pytest.fixture
def provider():
    obj = api.VcfUpgradeProvider("manager.test", "user", "secret")
    obj.client = Mock(base_url="https://manager.test")
    obj.manager_version = Mock(return_value=(9, 1))
    return obj


@pytest.mark.parametrize("dry_run", [False, True])
def test_domain_configuration_reconciliation_applies_all(provider, dry_run):
    provider.client.elements.return_value = [{"id": "feature-1", "type": "FEATURE"}]
    provider.client.post.return_value = {"id": "reconciliation-1"}

    result = provider.reconcile_configuration("domain-1", dry_run=dry_run)

    assert result["changed"]
    assert result["configurationIds"] == ["feature-1"]
    if dry_run:
        provider.client.post.assert_not_called()
        provider.client.wait_task.assert_not_called()
    else:
        provider.client.post.assert_called_once_with(
            "/v1/config-drift-reconciliations",
            {"reconciliationForResources": [{"resourceId": "domain-1", "applyAll": True}]},
            expected=(202,),
        )
        provider.client.wait_task.assert_called_once_with(
            "reconciliation-1",
            timeout=7200,
            interval=60,
            collection="/v1/config-drift-reconciliations",
        )


@pytest.mark.parametrize("outcome", ["active", "lost", "ambiguous"])
def test_configuration_reconciliation_recovers_only_the_selected_domain(provider, outcome):
    task = {
        "id": "reconciliation-1",
        "type": "CONFIGURATION_RECONCILIATION",
        "status": "In Progress",
        "resources": [{"type": "DOMAIN", "resourceId": "domain-1"}],
    }
    unrelated = {
        **task,
        "id": "other",
        "resources": [{"type": "DOMAIN", "resourceId": "domain-2"}],
    }
    if outcome == "active":
        provider.client.elements.side_effect = [[], [unrelated, task]]
    else:
        discovered = [unrelated, task] if outcome == "lost" else [unrelated]
        provider.client.elements.side_effect = [[{"id": "fix-1"}], [unrelated], discovered]
        provider.client.post.side_effect = transport.SddcConnectionError("response lost")

    if outcome == "ambiguous":
        with pytest.raises(ERROR, match="outcome unknown"):
            provider.reconcile_configuration("domain-1")
        provider.client.wait_task.assert_not_called()
    else:
        result = provider.reconcile_configuration("domain-1")
        assert result["taskId"] == "reconciliation-1"
        assert result["changed"] is (outcome == "lost")
        assert provider.client.wait_task.call_args.args == ("reconciliation-1",)
    assert provider.client.post.call_count == (outcome != "active")


def test_domain_configuration_reconciliation_skips_empty_list(provider):
    provider.client.elements.return_value = []

    assert not provider.reconcile_configuration("domain-1")["changed"]
    provider.client.elements.assert_any_call("/v1/config-drifts", {"resourceId": "domain-1"})
    provider.client.post.assert_not_called()
    provider.client.wait_task.assert_not_called()


def test_domain_configuration_reconciliation_propagates_failure(provider):
    provider.client.elements.return_value = [{"id": "feature-1"}]
    provider.client.post.return_value = {"id": "reconciliation-1"}
    provider.client.wait_task.side_effect = ERROR("Reconciliation failed")

    with pytest.raises(ERROR, match="Reconciliation failed"):
        provider.reconcile_configuration("domain-1")


def test_domain_configuration_reconciliation_propagates_rejection(provider):
    provider.client.elements.return_value = [{"id": "fix-1"}]
    error = transport.SddcHttpError(
        "POST", "/v1/config-drift-reconciliations", 400, "Reconciliation rejected"
    )
    provider.client.post.side_effect = error

    with pytest.raises(transport.SddcHttpError) as caught:
        provider.reconcile_configuration("domain-1")

    assert caught.value is error
    provider.client.post.assert_called_once()
    provider.client.wait_task.assert_not_called()


def bundle(version="9.1.0-123", status="SUCCESSFUL", component="SDDC_MANAGER", bid="bundle-1"):
    return {
        "id": bid,
        "version": version,
        "downloadStatus": status,
        "components": [{"type": component, "imageType": "PATCH", "toVersion": "9.1.0.0-456"}],
    }


@pytest.fixture
def sddc_manager_patch_catalog():
    """The bundle and release-catalog shapes reported for the 9.0.2 SDDC Manager patch."""
    patch = bundle("9.0.20-25151285", "PENDING", bid="patch-25151285")
    patch["type"] = "SDDC_MANAGER"
    patch["components"][0].update(imageType="UNKNOWN", toVersion="9.0.2.0-25151285")
    install = deepcopy(patch)
    install["id"] = "install-25151285"
    catalog = [
        {
            "components": [
                {
                    "name": "SDDC_MANAGER",
                    "versions": [
                        {
                            "productVersion": "9.0.2.0.25151285",
                            "artifacts": {
                                "bundles": [
                                    {"id": patch["id"], "type": "PATCH"},
                                    {"id": install["id"], "type": "INSTALL"},
                                ],
                            },
                        }
                    ],
                }
            ]
        }
    ]
    return patch, {
        "/v1/bundles": [install, patch],
        "/v1/releases/vcf/release-components": catalog,
    }


def test_sddc_manager_patch_discovery_finds_the_component_build_on_the_second_page(
    sddc_manager_patch_catalog,
):
    _, routes = sddc_manager_patch_catalog
    catalog_path = "/v1/releases/vcf/release-components"
    provider = api.VcfUpgradeProvider("manager.test", "user", "secret")
    request = Mock(
        side_effect=[
            response(data={"accessToken": "test-token"}),
            response(data={"elements": routes["/v1/bundles"]}),
            response(
                data={
                    "elements": [{"releaseVersion": "9.0.0.0", "components": []}],
                    "pageMetadata": {"pageNumber": 1, "totalPages": 2},
                }
            ),
            response(
                data={
                    "elements": routes[catalog_path],
                    "pageMetadata": {"pageNumber": 2, "totalPages": 2},
                }
            ),
        ]
    )
    provider.client.session.request = request

    assert provider.list_bundle_builds("9.0.2.0", "SDDC_MANAGER", "PATCH") == ["9.0.2.0-25151285"]
    filters = {"imageType": "PATCH", "lifecycleManagedBy": "SDDC_MANAGER_VCF"}
    assert [
        call.kwargs["params"]
        for call in request.call_args_list
        if call.args[1].endswith(catalog_path)
    ] == [filters, {**filters, "pageNumber": 2}]


@pytest.mark.parametrize("legacy_build", ["9.0.3.0-12345", "9.0.2.0-25151285"])
def test_exact_sddc_patch_only_requires_catalog_for_relevant_legacy_bundles(
    sddc_manager_patch_catalog, legacy_build
):
    patch, _ = sddc_manager_patch_catalog
    typed_patch = deepcopy(patch)
    typed_patch["components"][0]["imageType"] = "PATCH"
    legacy = deepcopy(patch)
    legacy["id"] = "legacy-bundle"
    legacy["components"][0]["toVersion"] = legacy_build
    provider = api.VcfUpgradeProvider("manager.test", "user", "secret")
    request = Mock(
        side_effect=[
            response(data={"accessToken": "test-token"}),
            response(data={"elements": [legacy, typed_patch]}),
            response(status=500),
        ]
    )
    provider.client.session.request = request

    target = "9.0.2.0.25151285"
    if legacy_build == typed_patch["components"][0]["toVersion"]:
        with pytest.raises(transport.SddcHttpError, match="release-components.*HTTP 500"):
            provider.find_bundle("SDDC_MANAGER", target, image_type="PATCH")
    else:
        assert provider.find_bundle("SDDC_MANAGER", target, image_type="PATCH")["id"] == patch["id"]
        assert [call.args[1].rsplit("/", 1)[-1] for call in request.call_args_list] == [
            "tokens",
            "bundles",
        ]


@pytest.mark.parametrize(
    "record,field,value",
    [
        pytest.param("component", "name", "VCENTER", id="different-catalog-component"),
        pytest.param("version", "productVersion", "9.0.2.0100-25151285", id="different-release"),
        pytest.param("version", "productVersion", "9.0.2.0-25151286", id="different-build"),
        pytest.param("artifact", "id", "another-bundle", id="different-bundle-id"),
        pytest.param("artifact", "type", "INSTALL", id="different-catalog-image-type"),
        pytest.param("depot", "imageType", "INSTALL", id="explicit-install"),
        pytest.param("depot", "toVersion", "9.0.2.0", id="buildless-depot-version"),
    ],
)
def test_sddc_unknown_bundle_requires_exact_catalog_evidence(
    sddc_manager_patch_catalog, record, field, value
):
    patch, routes = sddc_manager_patch_catalog
    component = routes["/v1/releases/vcf/release-components"][0]["components"][0]
    version = component["versions"][0]
    records = {
        "component": component,
        "version": version,
        "artifact": version["artifacts"]["bundles"][0],
        "depot": patch["components"][0],
    }
    records[record][field] = value
    server = SimulatedSddc()
    server.bundles = {patch["id"]: patch}
    server.release_catalog = routes["/v1/releases/vcf/release-components"]
    client = api.VcfUpgradeProvider("manager.test", "user", "secret")
    client.client.session.request = server.request

    assert client.find_bundle("SDDC_MANAGER", "9.0.2.0", image_type="PATCH") is None
    catalog_calls = [path for _, path, _ in server.calls if path.endswith("/release-components")]
    assert len(catalog_calls) == (0 if record == "depot" else 1)


def test_catalog_confirmed_downloaded_patch_keeps_precedence(sddc_manager_patch_catalog):
    patch, routes = sddc_manager_patch_catalog
    patch["downloadStatus"] = "SUCCESSFUL"
    typed = deepcopy(patch)
    typed.update(id="typed-pending", downloadStatus="PENDING")
    typed["components"][0]["imageType"] = "PATCH"
    unconfirmed = deepcopy(patch)
    unconfirmed["id"] = "unconfirmed-downloaded"
    catalog = routes["/v1/releases/vcf/release-components"]
    catalog[0]["components"][0]["versions"].append(
        {
            "productVersion": "invalid-catalog-version",
            "artifacts": {"bundles": [{"id": "absent-from-depot", "type": "PATCH"}]},
        }
    )
    server = SimulatedSddc()
    server.bundles = {row["id"]: row for row in (unconfirmed, typed, patch)}
    server.release_catalog = catalog
    client = api.VcfUpgradeProvider("manager.test", "user", "secret")
    client.client.session.request = server.request

    selected = client.find_bundle("SDDC_MANAGER", "9.0.2.0.25151285", image_type="PATCH")
    assert selected["id"] == patch["id"]
    assert selected["version"] == "9.0.20-25151285"
    assert api.bundle_target_version(selected) == "9.0.2.0-25151285"
    assert sum(path.endswith("/release-components") for _, path, _ in server.calls) == 1
    assert client.latest_bundle("SDDC_MANAGER", image_type="PATCH")["id"] == patch["id"]


def test_explicit_depot_image_queries_bypass_catalog(sddc_manager_patch_catalog):
    patch, _ = sddc_manager_patch_catalog
    server = SimulatedSddc()
    server.bundles[patch["id"]] = patch
    client = api.VcfUpgradeProvider("manager.test", "user", "secret")
    client.client.session.request = server.request

    assert client.list_bundle_builds("", "SDDC_MANAGER", "UNKNOWN") == [patch["version"]]
    assert client.list_bundle_builds("", "VCENTER", "PATCH") == [
        server.bundles["VCENTER"]["version"]
    ]
    assert not any(path.endswith("/release-components") for _, path, _ in server.calls)


def response(status=200, data=None, text=None):
    obj = Mock(status_code=status)
    obj.text = json.dumps(data if data is not None else {}) if text is None else text
    obj.json.return_value = data if data is not None else {}
    return obj


def test_configuration_reconciliation_uses_public_task_endpoint():
    obj = api.VcfUpgradeProvider("manager.test", "user", "secret")
    obj.client.session.request = Mock(
        side_effect=[
            response(data={"accessToken": "test-token"}),
            response(data={"elements": [{"id": "feature-1"}]}),
            response(data={"elements": []}),
            response(202, {"id": "reconciliation-1"}),
            response(data={"id": "reconciliation-1", "status": "Successful"}),
        ]
    )

    assert obj.reconcile_configuration("domain-1")["taskId"] == "reconciliation-1"

    assert [
        (call.args[0], call.args[1].removeprefix(obj.client.base_url))
        for call in obj.client.session.request.call_args_list
    ] == [
        ("POST", "/v1/tokens"),
        ("GET", "/v1/config-drifts"),
        ("GET", "/v1/tasks"),
        ("POST", "/v1/config-drift-reconciliations"),
        ("GET", "/v1/config-drift-reconciliations/reconciliation-1"),
    ]


def test_http_error_reports_whitelisted_api_message_without_secrets():
    obj = transport.SddcManagerClient("manager.test", "u", "secret")
    obj._token = "token"
    obj.session.request = Mock(
        return_value=response(
            400,
            {
                "errorCode": "UPGRADE_EXISTS",
                "message": "An upgrade already exists secret",
                "causes": [{"message": "draft 1"}],
                "ignored": "x",
            },
        )
    )
    with pytest.raises(transport.SddcHttpError) as err:
        obj.post("/v1/upgrades", {"password": "secret"})
    text = str(err.value)
    assert "HTTP 400" in text and "UPGRADE_EXISTS" in text and "draft 1" in text
    assert "secret" not in text and "ignored" not in text


def test_transport_refreshes_token_once_and_disables_redirects():
    obj = transport.SddcManagerClient("manager.test", "u", "secret")
    obj.session.request = Mock(
        side_effect=[
            response(data={"accessToken": "first"}),
            response(401),
            response(data={"accessToken": "second"}),
            response(data={"id": "ok"}),
        ]
    )
    assert obj.get("/v1/domains")["id"] == "ok"
    calls = obj.session.request.call_args_list
    assert len(calls) == 4
    assert all(call.kwargs["allow_redirects"] is False for call in calls)
    assert calls[-1].kwargs["headers"]["Authorization"] == "Bearer second"


def test_transport_does_not_expose_error_response_or_retry_ambiguous_post():
    obj = transport.SddcManagerClient("manager.test", "u", "secret")
    obj._token = "token"
    obj.session.request = Mock(return_value=response(500, text="password=secret"))
    with pytest.raises(ERROR) as exc:
        obj.post("/v1/upgrades", {})
    assert "secret" not in str(exc.value)
    assert obj.session.request.call_count == 1
    obj.session.request.side_effect = requests.ConnectionError("password=secret")
    with pytest.raises(transport.SddcConnectionError) as exc:
        obj.post("/v1/upgrades", {})
    assert "secret" not in str(exc.value)


def test_retry_connection_failure_is_wrapped():
    obj = transport.SddcManagerClient("manager.test", "u", "secret")
    obj._token = "old"
    obj.session.request = Mock(
        side_effect=[
            response(401),
            response(data={"accessToken": "new"}),
            requests.ConnectionError("secret"),
        ]
    )
    with pytest.raises(transport.SddcConnectionError):
        obj.get("/v1/domains")


@pytest.mark.parametrize(
    "host",
    ["http://manager.test", "https://u:p@manager.test", "https://manager.test/path"],
)
def test_invalid_origins_rejected(host):
    with pytest.raises(ERROR):
        transport.SddcManagerClient(host, "u", "secret")


def test_tls_and_false_string():
    assert transport.SddcManagerClient("manager.test", "u", "p").verify_ssl is True
    assert (
        transport.SddcManagerClient("manager.test", "u", "p", verify_ssl="false").verify_ssl
        is False
    )


def test_invalid_json_and_absolute_paths_rejected():
    obj = transport.SddcManagerClient("manager.test", "u", "secret")
    obj._token = "token"
    obj.session.request = Mock(return_value=response())
    obj.session.request.return_value.json.side_effect = ValueError()
    with pytest.raises(ERROR, match="invalid JSON"):
        obj.get("/v1/domains")
    with pytest.raises(ERROR, match="relative"):
        obj.get("https://other.test/v1/domains")


@pytest.mark.parametrize("first_page", [0, 1])
def test_pagination_follows_endpoint_numbering_by_default(first_page):
    obj = transport.SddcManagerClient("manager.test", "u", "secret")
    pages = range(first_page, first_page + 3)
    obj.get = Mock(
        side_effect=[
            {"elements": [item], "pageMetadata": {"pageNumber": page, "totalPages": 3}}
            for item, page in enumerate(pages, start=1)
        ]
    )
    filters = {"domainId": "domain-1"}
    assert obj.elements("/v1/bundles", filters) == [1, 2, 3]
    assert [call.kwargs["params"] for call in obj.get.call_args_list] == [
        filters,
        {**filters, "pageNumber": first_page + 1},
        {**filters, "pageNumber": first_page + 2},
    ]


@pytest.mark.parametrize("first", [0, 1])
def test_pagination_can_start_on_the_last_page(first):
    client = transport.SddcManagerClient("manager.test", "u", "secret")
    last = first + 1
    client.get = Mock(
        side_effect=[
            {"elements": ["first"], "pageMetadata": {"pageNumber": first, "totalPages": 2}},
            {"elements": ["last"], "pageMetadata": {"pageNumber": last, "totalPages": 2}},
        ]
    )
    assert client.elements("/example", {"pageNumber": last}) == ["last"]


def test_pagination_requires_the_first_page_number_when_more_pages_exist():
    obj = transport.SddcManagerClient("manager.test", "u", "secret")
    obj.get = Mock(return_value={"elements": [1], "pageMetadata": {"totalPages": 2}})

    with pytest.raises(ERROR, match="Missing pageNumber for paginated response"):
        obj.elements("/v1/bundles")
    obj.get.assert_called_once_with("/v1/bundles", params=None)


def test_detect_current_release_uses_releases_api(provider):
    provider.client.elements.return_value = [{"version": "9.0.2.0"}]
    assert provider.current_domain_version("domain-1") == "9.0.2.0"
    provider.client.elements.assert_called_once_with("/v1/releases", {"domainId": "domain-1"})


def test_release_selection(provider):
    provider.client.elements.return_value = [
        {"version": v, "bom": [{"name": "SDDC_MANAGER"}]} for v in ["9.0.1.0", "9.0.3.0", "9.1.0.0"]
    ]
    assert provider.list_target_versions(
        "SDDC_MANAGER", domain_id="domain-1", current_version="9.0.2.0"
    ) == ["9.1.0.0", "9.0.3.0"]


def test_release_discovery_compares_release_versions_not_build_numbers(provider):
    provider.client.elements.return_value = [
        {"version": version, "bom": [{"name": "VCENTER"}]}
        for version in ["9.0.0.0-200", "9.0.0.1-100", "9.1.0.0-100"]
    ]
    assert provider.list_target_versions(
        "VCENTER", domain_id="domain-1", current_version="9.0.0.0-100"
    ) == ["9.1.0.0-100", "9.0.0.1-100"]
    assert provider.list_target_versions(
        "VCENTER",
        domain_id="domain-1",
        current_version="9.0.0.0-100",
        min_bump="MAJOR_OR_MINOR",
    ) == ["9.1.0.0-100"]


def test_patch_precision_and_exact_build():
    assert api._version_match("9.1.0.0", "9.1.0-123")
    assert not api._version_match("9.1.0.1", "9.1.0.2-123")
    assert not api._version_match("9.1.0-1", "9.1.0-2")


def test_bundle_ambiguity_includes_not_yet_downloaded_builds(provider):
    provider.client.elements.return_value = [bundle(), bundle("9.1.0-999", "AVAILABLE")]
    with pytest.raises(ERROR, match="Multiple"):
        provider.find_bundle("SDDC_MANAGER", "9.1.0", "SUCCESSFUL", image_type="PATCH")


def test_duplicate_identical_bundle_rows_are_safe(provider):
    provider.client.elements.return_value = [bundle(), bundle()]
    assert provider.find_bundle("SDDC_MANAGER", "9.1.0-123", image_type="PATCH")["id"] == "bundle-1"


def test_different_ids_same_status_selects_the_first(provider):
    provider.client.elements.return_value = [bundle(), bundle(bid="bundle-2")]
    assert provider.find_bundle("SDDC_MANAGER", "9.1.0-123", image_type="PATCH")["id"] == "bundle-1"


def test_duplicate_build_prefers_the_downloaded_entry(provider):
    provider.client.elements.return_value = [
        bundle(status="PENDING", bid="bundle-pending"),
        bundle(status="SUCCESSFUL", bid="bundle-done"),
    ]
    assert (
        provider.find_bundle("SDDC_MANAGER", "9.1.0-123", image_type="PATCH")["id"] == "bundle-done"
    )


def test_duplicate_build_with_no_downloaded_entry_selects_the_first(provider):
    provider.client.elements.return_value = [
        bundle(status="PENDING", bid="bundle-1"),
        bundle(status="PENDING", bid="bundle-2"),
    ]
    assert provider.find_bundle("SDDC_MANAGER", "9.1.0-123", image_type="PATCH")["id"] == "bundle-1"


@pytest.mark.parametrize("status", ["SUCCESSFUL", "IN_PROGRESS", "SCHEDULED"])
def test_download_does_not_retrigger_existing_or_active_bundle(provider, status):
    provider.client.elements.return_value = [bundle(status=status)]
    assert (
        provider.ensure_bundle_download("SDDC_MANAGER", "9.1.0-123", image_type="PATCH")["changed"]
        is False
    )
    provider.client.patch.assert_not_called()


def test_download_patch_payload(provider):
    provider.client.elements.return_value = [bundle(status="AVAILABLE")]
    assert provider.ensure_bundle_download("SDDC_MANAGER", "9.1.0-123", image_type="PATCH")[
        "changed"
    ]
    provider.client.patch.assert_called_once_with(
        "/v1/bundles/bundle-1", {"bundleDownloadSpec": {"downloadNow": True}}
    )


@pytest.mark.parametrize("component", ["SDDC_MANAGER", "NSX_T_MANAGER", "VCENTER", "HOST"])
def test_create_payloads(provider, component):
    provider.assess_upgrade = Mock(return_value=Assessment("AVAILABLE", "server"))
    provider.client.elements.return_value = [
        {
            "resource": {"resourceId": "domain-1", "type": "DOMAIN"},
            "bundleId": "bundle-1",
            "status": "AVAILABLE",
        }
    ]
    provider.client.get.side_effect = lambda path: (
        {"domain": {"id": "domain-1"}}
        if "clusters" in path
        else {"nsxtCluster": {"vipFqdn": "nsx.test"}}
    )
    provider.client.post.return_value = {
        "id": "task-1",
        "resources": [{"type": "UPGRADE_ID", "resourceId": "upgrade-1"}],
    }
    options = (
        {"cluster_id": "cluster-1", "personality_id": "personality-1"}
        if component == "HOST"
        else {}
    )
    result = provider.create_upgrade(
        "domain-1",
        "bundle-1",
        "9.1.0-123",
        component,
        schedule_for_later=False,
        **options,
    )
    assert result["upgradeId"] == "upgrade-1"
    path, payload = provider.client.post.call_args.args
    assert path == "/v1/upgrades"
    assert payload["resourceType"] == ("CLUSTER" if component == "HOST" else "DOMAIN")
    assert payload["draftMode"] is (component != "SDDC_MANAGER")
    if component == "SDDC_MANAGER":
        assert payload["resourceUpgradeSpecs"][0]["upgradeNow"] is True
        assert payload["resourceUpgradeSpecs"][0]["toVersion"] == "9.1.0-123"
    elif component == "NSX_T_MANAGER":
        assert payload["nsxtUpgradeUserInputSpecs"][0]["nsxtId"] == "nsx.test"
    elif component == "VCENTER":
        assert "vcenterUpgradeUserInputSpecs" not in payload
    else:
        assert (
            payload["resourceUpgradeSpecs"][0]["personalitySpec"]["personalityId"]
            == "personality-1"
        )


def _rdu_payload(provider, **options):
    return provider.build_upgrade_payload(
        "domain-1",
        "bundle-1",
        "9.1.0-123",
        "VCENTER",
        **options,
    )["vcenterUpgradeUserInputSpecs"][0]["temporaryNetwork"]


def test_vcenter_rdu_static_network_payload(provider):
    net = _rdu_payload(
        provider,
        vcenter_network_mode="static",
        vcenter_temporary_ip="10.0.0.5",
        vcenter_temporary_subnet_mask="255.255.255.0",
        vcenter_temporary_gateway="10.0.0.1",
    )
    assert net == {
        "networkMode": "STATIC",
        "ipAddress": "10.0.0.5",
        "subnetMask": "255.255.255.0",
        "gateway": "10.0.0.1",
    }


def test_vcenter_mechanism_is_selected_by_sddc_manager(provider):
    payload = provider.build_upgrade_payload("domain-1", "bundle-1", "9.1.0-123", "VCENTER")
    assert "vcenterUpgradeUserInputSpecs" not in payload
    # A resumed upgrade may report any server-selected mechanism.
    provider.validate_recovered_options(
        {"id": "u", "vcenterUpgradeUserInputSpec": {"upgradeMechanism": "Migration"}},
        payload,
    )


@pytest.mark.parametrize("mechanism", ["InPlace", "Migration", "ReducedDowntimeMigration"])
def test_vcenter_explicit_mechanism_payload(provider, mechanism):
    payload = provider.build_upgrade_payload(
        "domain-1",
        "bundle-1",
        "9.0.0-123",
        "VCENTER",
        vcenter_upgrade_mechanism=mechanism,
    )
    assert payload["vcenterUpgradeUserInputSpecs"][0]["upgradeMechanism"] == mechanism


def test_vcenter_network_options_do_not_override_server_mechanism(provider):
    payload = provider.build_upgrade_payload(
        "domain-1",
        "bundle-1",
        "9.0.0.0.24755230",
        "VCENTER",
        vcenter_network_mode="STATIC",
        vcenter_temporary_ip="10.0.0.5",
        vcenter_temporary_subnet_mask="255.255.255.0",
        vcenter_temporary_gateway="10.0.0.1",
    )
    assert "upgradeMechanism" not in payload["vcenterUpgradeUserInputSpecs"][0]


def test_vcenter_rdu_automatic_network_payload(provider):
    assert _rdu_payload(provider, vcenter_network_mode="AUTOMATIC") == {"networkMode": "AUTOMATIC"}


@pytest.mark.parametrize(
    "options",
    [
        {"vcenter_network_mode": "STATIC"},
        {
            "vcenter_network_mode": "STATIC",
            "vcenter_temporary_ip": "bad",
            "vcenter_temporary_subnet_mask": "255.255.255.0",
            "vcenter_temporary_gateway": "10.0.0.1",
        },
        {"vcenter_temporary_ip": "10.0.0.5"},
        {"vcenter_network_mode": "MANUAL"},
    ],
)
def test_vcenter_rdu_invalid_network_options(provider, options):
    with pytest.raises(Exception):
        _rdu_payload(provider, **options)


def test_hcx_uses_patch_bundle_not_install(provider):
    def bundle(bundle_id, image_type, status):
        return {
            "id": bundle_id,
            "version": "9.2.0-12345678",
            "downloadStatus": status,
            "components": [
                {
                    "type": "HCX",
                    "imageType": image_type,
                    "toVersion": "9.2.0.0.25892579",
                }
            ],
        }

    provider.client.elements.return_value = [
        bundle("patch", "PATCH", "PENDING"),
        bundle("install", "INSTALL", "SUCCESSFUL"),
    ]
    assert provider.find_bundle("HCX", "9.2.0-12345678", image_type="PATCH")["id"] == "patch"
    assert provider.find_bundle("HCX", "9.2.0-12345678", "SUCCESSFUL", image_type="PATCH") is None


def test_nsx_edge_payload_is_edge_only(provider):
    provider.client.get.return_value = {"nsxtCluster": {"vipFqdn": "nsx.test"}}
    payload = provider.build_upgrade_payload("domain-1", "bundle-1", "9.1.0-123", "NSX_EDGE")
    assert payload["draftMode"] is True
    assert payload["nsxtUpgradeUserInputSpecs"][0]["nsxtUpgradeOptions"] == {
        "isMpUpgrade": False,
        "isDatapathApplianceUpgrade": True,
        "isEdgeOnlyUpgrade": False,
        "isHostClustersUpgradeParallel": False,
        "isEdgeClustersUpgradeParallel": False,
    }


@pytest.mark.parametrize(
    "kwargs",
    [
        {"component_type": "INVALID"},
        {"component_type": "SDDC_MANAGER", "draft_mode": True},
        {"component_type": "NSX_T_MANAGER", "draft_mode": False},
        {"component_type": "SDDC_MANAGER", "schedule_for_later": True},
        {"component_type": "HOST"},
    ],
)
def test_create_invalid_arguments_never_submit(provider, kwargs):
    with pytest.raises(ERROR):
        provider.create_upgrade("domain-1", "bundle-1", "9.1.0-123", **kwargs)
    provider.client.post.assert_not_called()


def test_scheduled_creation(provider):
    provider.client.elements.return_value = [
        {"sddcManagerBundle": {"id": "bundle-1"}, "applicabilityStatus": "APPLICABLE"}
    ]
    provider.client.post.return_value = {"id": "upgrade-1"}
    provider.create_upgrade(
        "domain-1",
        "bundle-1",
        "9.1.0-123",
        component_type="SDDC_MANAGER",
        schedule_for_later=True,
        scheduled_timestamp="2030-01-01T00:00:00Z",
    )
    spec = provider.client.post.call_args.args[1]["resourceUpgradeSpecs"][0]
    assert spec["upgradeNow"] is False
    assert spec["scheduledTimestamp"] == "2030-01-01T00:00:00Z"


def test_execute_draft_defaults_to_immediate_execution(provider):
    provider.client.get.return_value = {"status": "DRAFT"}

    assert provider.execute_upgrade("upgrade-1")["changed"] is True
    provider.client.patch.assert_called_once_with("/v1/upgrades/upgrade-1", {"upgradeNow": True})


def test_execute_is_idempotent_and_rejects_failure(provider):
    provider.client.get.return_value = {"status": "IN_PROGRESS"}
    assert provider.execute_upgrade("upgrade-1", False)["changed"] is False
    provider.client.patch.assert_not_called()
    provider.client.get.return_value = {"status": "FAILED"}
    with pytest.raises(ERROR):
        provider.execute_upgrade("upgrade-1", False)


@pytest.mark.parametrize("component", ["NSX_T_MANAGER", "VCENTER", "HOST"])
def test_precheck_selects_checks_and_component_specific_context(provider, component):
    provider.client.get.side_effect = (
        [
            bundle(component=component),
            {"nsxtCluster": {"vipFqdn": "nsx.test"}, "vcenters": [{"fqdn": "vc.test"}]},
        ]
        if component != "HOST"
        else [bundle(component=component)]
    )
    provider.client.post.side_effect = [
        {
            "queryId": "query-1",
            "resources": [
                {
                    "resourceId": {
                        "VCENTER": "vc.test",
                        "NSX_T_MANAGER": "nsx.test",
                    }.get(component, "resource-1"),
                    "resourceType": component,
                    "resourceName": "test",
                    "checkSets": [{"checkSetId": "check-1"}],
                }
            ],
        },
        {"id": "run-1"},
    ]
    assert (
        provider.start_precheck("upgrade-1", "domain-1", "bundle-1", component)["checkSetId"]
        == "run-1"
    )
    payload = provider.client.post.call_args.args[1]
    assert payload["resources"][0]["checkSets"] == [{"checkSetId": "check-1"}]
    if component == "HOST":
        assert payload["metadata"]["upgradeId"] == "upgrade-1"
        assert "contextVariables" not in payload
    else:
        assert payload["contextVariables"] == {"upgradeId": "upgrade-1"}


def test_sddc_manager_precheck_rejects_domain_only_response(provider):
    provider.client.get.return_value = bundle()
    provider.client.elements.return_value = [{"domain": {"id": "domain-1"}, "fqdn": "sddc.test"}]
    provider.client.post.return_value = {
        "queryId": "query-1",
        "resources": [{"resourceId": "domain-1", "resourceType": "DOMAIN"}],
    }

    with pytest.raises(ERROR, match="selected SDDC_MANAGER resource"):
        provider.start_precheck(None, "domain-1", "bundle-1", "SDDC_MANAGER")
    provider.client.post.assert_called_once()
    assert provider.client.post.call_args.args[0] == "/v1/system/check-sets/queries"


@pytest.mark.parametrize(
    "data",
    [
        {"status": "FAILED"},
        {"status": "SUCCESSFUL"},
        {
            "validationResult": {
                "nestedErrors": [{"notifications": [{"severity": "ERROR", "message": "failed"}]}]
            }
        },
        {
            "validationResult": {},
            "presentedArtifactsMap": {"validation-domain-summary": [{"criticalGapsCount": 1}]},
        },
    ],
)
def test_precheck_failure_blocks_upgrade(provider, data):
    provider.client.get.return_value = data
    with pytest.raises(ERROR, match="failed"):
        provider.wait_precheck("run-1", timeout=1, interval=0.01)


def test_info_error_codes_do_not_fail_a_successful_precheck(provider):
    info = {
        "errorCode": "BASELINER_TARGET_STATE_VALIDATION.info",
        "context": {"severity": "INFO"},
    }
    provider.client.get.return_value = {
        "status": "COMPLETED_WITH_SUCCESS",
        "validationResult": {**info, "nestedErrors": [info]},
        "presentedArtifactsMap": {
            "validation-domain-summary": [{"criticalGapsCount": 0.0, "errorValidationsCount": 0.0}]
        },
    }
    result = provider.wait_precheck("run-1", timeout=1, interval=0.01)
    assert result["failed"] is False and result["issues"] == []


def test_precheck_reports_importance_and_severity_for_each_finding(provider):
    provider.client.get.return_value = {
        "status": "COMPLETED_WITH_SUCCESS",
        "validationResult": {
            "errorCode": "aggregate",
            "context": {"severity": "ERROR"},
            "nestedErrors": [
                {
                    "errorCode": "backup.error",
                    "context": {
                        "severity": "ERROR",
                        "importanceLevel": "CRITICAL",
                        "validationName": "vCenter backup",
                        "validationStatus": "VALIDATION_FAILED",
                    },
                    "message": "Backup missing",
                    "remediationMessage": "Perform a backup",
                },
                {
                    "errorCode": "bundle.warning",
                    "context": {
                        "severity": "WARNING",
                        "importanceLevel": "WARNING",
                        "validationName": "Upgrade bundle validation",
                    },
                },
            ],
        },
    }
    result = provider.precheck_status("run-1")
    backup = next(i for i in result["issues"] if i.get("validationName") == "vCenter backup")
    assert backup["importanceLevel"] == "CRITICAL"
    assert backup["validationStatus"] == "VALIDATION_FAILED"
    assert backup["remediationMessage"] == "Perform a backup"
    with pytest.raises(ERROR) as exc:
        provider.wait_precheck("run-1", timeout=1, interval=0.01)
    assert "vCenter backup (severity=ERROR, importance=CRITICAL)" in str(exc.value)
    assert "Upgrade bundle validation (severity=WARNING, importance=WARNING)" in str(exc.value)


def test_error_severity_error_code_still_fails(provider):
    provider.client.get.return_value = {
        "status": "COMPLETED_WITH_SUCCESS",
        "validationResult": {
            "errorCode": "X.error",
            "context": {"severity": "ERROR"},
            "message": "bad",
        },
    }
    with pytest.raises(ERROR, match="failed"):
        provider.wait_precheck("run-1", timeout=1, interval=0.01)


def test_partial_validation_does_not_mean_finished(provider):
    provider.client.get.return_value = {"status": "IN_PROGRESS", "validationResult": {}}
    assert provider.precheck_status("run-1")["isFinished"] is False


@pytest.mark.parametrize(
    "status",
    [
        "FAILED",
        "CANCELLED",
        "COMPLETED_WITH_FAILURE",
        "COMPLETED_WITH_WARNING",
        "SKIPPED",
    ],
)
def test_terminal_upgrade_failure(provider, status):
    provider.client.get.return_value = {"status": status}
    with pytest.raises(ERROR, match=status):
        provider.wait_upgrade("upgrade-1", timeout=1, interval=0.01)


@pytest.mark.parametrize("timeout,interval", [(0, 1), (1, 0), (-1, 1), (float("nan"), 1)])
def test_invalid_polling_rejected(provider, timeout, interval):
    with pytest.raises(ERROR):
        provider.wait_upgrade("upgrade-1", timeout, interval)


def test_postcondition_checks_component_build(provider):
    provider.client.get.side_effect = [{"status": "ACTIVE"}, bundle()]
    provider.client.elements.return_value = [
        {"domain": {"id": "domain-1"}, "version": "9.1.0.0-000"}
    ]
    assert (
        provider.validate_post_upgrade("domain-1", "SDDC_MANAGER", bundle_id="bundle-1")["healthy"]
        is False
    )


def _approved_components(components, target_version):
    return [
        {
            "target_version": target_version,
            "schedule_for_later": False,
            **({"type": spec} if isinstance(spec, str) else spec),
        }
        for spec in components
    ]


def _run_sequence(orch, components, target_version="9.1.0-123", domain_id="domain-1", **kwargs):
    return orch.sequence(
        _approved_components(components, target_version), domain_id=domain_id, **kwargs
    )


def _full_upgrade(orch, component, version, **kwargs):
    return orch.full_upgrade(
        component, version, domain_id="domain-1", schedule_for_later=False, **kwargs
    )


@pytest.fixture
def workflow(provider, tmp_path):
    provider.assess_upgrade = Mock(
        side_effect=lambda *args, completed=False: Assessment(
            "COMPLETED" if completed else "AVAILABLE", "SDDC Manager"
        )
    )
    provider.find_bundle = Mock(return_value=bundle())
    provider.resolve_upgrade_resource = Mock(return_value="resource-1")
    provider.management_domain_id = Mock()
    provider.plan = Mock(
        return_value={
            "domainId": "domain-1",
            "bundleId": "bundle-1",
            "targetVersion": "9.1.0-123",
        }
    )
    provider.create_upgrade = Mock(
        spec=provider.create_upgrade,
        return_value={"upgradeId": "upgrade-1", "draftModeUsed": False},
    )
    # Preserve the real signature, used to validate options before mutations.
    provider.build_upgrade_payload = Mock(return_value={})
    provider.wait_upgrade = Mock(return_value={"upgradeStatus": "COMPLETED_WITH_SUCCESS"})
    provider.validate_post_upgrade = Mock(return_value={"healthy": True})
    provider.wait_draft = Mock()
    provider.start_precheck = Mock(return_value={"checkSetId": "run-1"})
    provider.wait_precheck = Mock(return_value={"failed": False})
    provider.execute_upgrade = Mock(return_value={"changed": True})
    provider.find_upgrade = Mock(return_value=None)
    provider.validate_recovered_options = Mock()
    provider.active_bundle = Mock(return_value=None)
    provider.find_precheck = Mock(return_value=None)
    provider.find_personality = Mock(return_value=None)
    orch = orchestration.VcfUpgradeOrchestrator(provider, cachedir=tmp_path)
    return orch, provider


def test_single_component_runs_and_rerun_skips(workflow):
    orch, obj = workflow
    assert _full_upgrade(orch, "SDDC_MANAGER", "9.1.0-123")["changed"] is True
    obj.find_upgrade.return_value = {"id": "upgrade-1", "status": "IN_PROGRESS"}
    assert _full_upgrade(orch, "SDDC_MANAGER", "9.1.0-123")["changed"] is False
    obj.create_upgrade.assert_called_once()
    assert obj.validate_post_upgrade.call_count == 2


def test_post_upgrade_validation_retries_transient_connection_error(workflow, monkeypatch):
    orch, obj = workflow
    monkeypatch.setattr(orchestration.time, "sleep", lambda _s: None)
    obj.validate_post_upgrade.side_effect = [
        orchestration.SddcConnectionError("connection failed"),
        {"healthy": True},
    ]
    result = _full_upgrade(orch, "SDDC_MANAGER", "9.1.0-123")
    assert result["data"]["sequence"][0]["status"] == "COMPLETED"
    assert obj.validate_post_upgrade.call_count == 2


def test_post_upgrade_validation_does_not_retry_client_error(workflow, monkeypatch):
    orch, obj = workflow
    monkeypatch.setattr(orchestration.time, "sleep", lambda _s: None)
    obj.validate_post_upgrade.side_effect = orchestration.SddcHttpError("GET", "/v1/x", 404)
    with pytest.raises(orchestration.SddcHttpError):
        _full_upgrade(orch, "SDDC_MANAGER", "9.1.0-123")
    assert obj.validate_post_upgrade.call_count == 1


def test_sddc_manager_precheck_runs_before_create(workflow):
    orch, obj = workflow
    calls = []
    obj.start_precheck.side_effect = lambda *a, **k: (
        calls.append("precheck") or {"checkSetId": "run-1"}
    )
    obj.create_upgrade.side_effect = lambda **k: (
        calls.append("create")
        or {
            "upgradeId": "upgrade-1",
            "draftModeUsed": False,
        }
    )
    _full_upgrade(orch, "SDDC_MANAGER", "9.1.0-123")
    assert calls == ["precheck", "create"]
    assert obj.start_precheck.call_args.args[0] is None


def test_sddc_manager_failed_precheck_blocks_create_and_rerun_starts_fresh(workflow):
    orch, obj = workflow
    obj.wait_precheck.return_value = {
        "failed": True,
        "issues": [
            {"validationName": "Disk space", "severity": "ERROR", "importanceLevel": "CRITICAL"}
        ],
    }
    with pytest.raises(ERROR, match=r"Disk space \(severity=ERROR, importance=CRITICAL\)"):
        _full_upgrade(orch, "SDDC_MANAGER", "9.1.0-123")
    obj.create_upgrade.assert_not_called()
    obj.wait_precheck.return_value = {"failed": False}
    _full_upgrade(orch, "SDDC_MANAGER", "9.1.0-123")
    assert obj.start_precheck.call_count == 2
    obj.create_upgrade.assert_called_once()


def test_resume_after_monitor_failure_reuses_upgrade_id(workflow):
    orch, obj = workflow
    obj.wait_upgrade.side_effect = ERROR("interrupted")
    with pytest.raises(ERROR):
        _full_upgrade(orch, "SDDC_MANAGER", "9.1.0-123")
    obj.wait_upgrade.side_effect = None
    obj.find_upgrade.return_value = {"id": "upgrade-1", "status": "IN_PROGRESS"}
    assert _full_upgrade(orch, "SDDC_MANAGER", "9.1.0-123")["changed"] is False
    obj.create_upgrade.assert_called_once()


def test_lost_nsx_creation_reply_recovers_remote_draft(workflow):
    orch, provider = workflow
    provider.create_upgrade.side_effect = transport.SddcConnectionError("lost response")
    provider.find_upgrade.side_effect = [
        None,
        None,
        {"id": "remote-draft", "status": "DRAFT"},
    ]
    result = _stage(orch, "NSX_T_MANAGER", "precheck")
    assert result["data"]["sequence"][0]["upgradeId"] == "remote-draft"
    provider.create_upgrade.assert_called_once()
    provider.execute_upgrade.assert_not_called()


def test_lost_creation_reply_without_remote_upgrade_stops(workflow):
    orch, provider = workflow
    provider.create_upgrade.side_effect = transport.SddcConnectionError("lost response")
    with pytest.raises(ERROR, match="Creation outcome unknown"):
        _stage(orch, "NSX_T_MANAGER", "precheck")
    provider.create_upgrade.assert_called_once()
    provider.execute_upgrade.assert_not_called()


def test_rejected_creation_is_reported_as_is(workflow):
    orch, provider = workflow
    provider.create_upgrade.side_effect = transport.SddcHttpError(
        "POST", "/v1/upgrades", 400, "invalid spec"
    )
    with pytest.raises(ERROR, match="invalid spec"):
        _stage(orch, "NSX_T_MANAGER", "precheck")
    provider.create_upgrade.assert_called_once()


def test_create_only_draft_then_resume_full_workflow(workflow):
    orch, obj = workflow
    obj.create_upgrade.return_value["draftModeUsed"] = True
    seq = [{"type": "NSX_T_MANAGER"}]
    assert _run_sequence(orch, seq, "9.1.0-123", create_only=True)["changed"]
    obj.execute_upgrade.assert_not_called()
    obj.find_upgrade.return_value = {"id": "upgrade-1", "status": "DRAFT"}
    assert _run_sequence(orch, seq, "9.1.0-123")["changed"]
    obj.create_upgrade.assert_called_once()
    obj.start_precheck.assert_called_once()
    obj.execute_upgrade.assert_called_once()


def test_skip_inapplicable_skips_absent_or_current_component(workflow):
    orch, obj = workflow
    obj.client.get.return_value = {"nsxtCluster": None}
    spec = {"type": "NSX_EDGE", "skip_inapplicable": True}
    result = _run_sequence(orch, [spec], "9.1.0-123")
    assert result["changed"] is False
    assert result["data"]["sequence"][0]["skipped"] is True
    obj.create_upgrade.assert_not_called()
    obj.find_bundle.assert_called_once_with("NSX_EDGE", "9.1.0-123", image_type="PATCH")


@pytest.mark.parametrize("previous_create_attempt", [False, True])
def test_absent_hcx_skips_every_stage_without_submitting(workflow, previous_create_attempt):
    orch, obj = workflow
    spec = {"type": "HCX", "skip_inapplicable": True}
    if previous_create_attempt:
        obj.client.get.return_value = {"hcxManagers": [{"id": "hcx-1"}]}
        obj.create_upgrade.side_effect = transport.SddcHttpError(
            "POST", "/v1/upgrades", 400, "UPGRADE_SPEC_BUNDLE_NOT_AVAILABLE"
        )
        with pytest.raises(ERROR, match="UPGRADE_SPEC_BUNDLE_NOT_AVAILABLE"):
            _run_sequence(orch, [spec], "9.1.0-123", stage="precheck")
        obj.create_upgrade.reset_mock()

    obj.client.get.return_value = {"hcxManagers": []}
    for stage in ("validate", "precheck", "upgrade", "report"):
        result = _run_sequence(orch, [spec], "9.1.0-123", stage=stage)
        assert result["changed"] is False
        assert (
            result["comment"] == "VCF upgrade skipped for HCX (HCX is not deployed in the domain)"
        )

    obj.create_upgrade.assert_not_called()
    obj.start_precheck.assert_not_called()


def test_skip_inapplicable_runs_when_applicable_and_resumes_started_component(workflow):
    orch, obj = workflow
    spec = {"type": "SDDC_MANAGER", "skip_inapplicable": True}
    assert _run_sequence(orch, [spec], "9.1.0-123")["changed"] is True
    obj.create_upgrade.assert_called_once()
    # The matching upgrade's successful status is enough to proceed to inventory verification.
    obj.find_upgrade.return_value = {
        "id": "upgrade-1",
        "status": "COMPLETED_WITH_SUCCESS",
    }
    obj.assess_upgrade.reset_mock()
    assert _run_sequence(orch, [spec], "9.1.0-123")["changed"] is False
    assert obj.assess_upgrade.call_args.kwargs["completed"]
    obj.create_upgrade.assert_called_once()


def completed_edge_upgrade():
    return {
        "id": "edge-upgrade-1",
        "status": "COMPLETED_WITH_SUCCESS",
        "bundleId": "bundle-1",
        "resourceUpgradeSpecs": [{"type": "DOMAIN", "resourceId": "domain-1"}],
        "nsxtUpgradeUserInputSpec": {
            "nsxtUpgradeOptions": {
                "isMpUpgrade": False,
                "isDatapathApplianceUpgrade": True,
            }
        },
    }


@pytest.mark.parametrize("stage", ["validate", "precheck", "upgrade", "report"])
def test_completed_edge_resources_skip_without_history(workflow, stage):
    orch, obj = workflow
    obj.assess_upgrade = Mock(return_value=Assessment("COMPLETED", "NSX resources"))
    result = _run_sequence(orch, ["NSX_EDGE"], stage=stage)
    assert not result["changed"]
    assert result["data"]["sequence"][0]["skipped"]
    obj.create_upgrade.assert_not_called()
    obj.start_precheck.assert_not_called()


@pytest.mark.parametrize("target", ["9.1.0-123", "latest"])
def test_run_sequence_uses_component_targets(workflow, monkeypatch, target):
    orch, provider = workflow
    monkeypatch.setattr(execution, "_orch", lambda **kwargs: orch)
    monkeypatch.setattr(
        execution,
        "_u",
        lambda: {
            "domain_id": "domain-1",
            "target_release": "9.1.0.0",
            "sequence": [
                {"type": "SDDC_MANAGER", "target_version": target, "schedule_for_later": False},
                {"type": "VCENTER", "target_version": "9.2.0-456", "schedule_for_later": False},
            ],
        },
    )
    execution.run_sequence(dry_run=True)
    assert [call.args[:2] for call in provider.find_bundle.call_args_list] == [
        ("SDDC_MANAGER", target),
        ("VCENTER", "9.2.0-456"),
    ]
    provider.create_upgrade.assert_not_called()


def test_expanded_host_clusters_use_component_target(workflow):
    orch, _ = workflow
    expanded = orch._expand(
        _approved_components(
            [
                {
                    "type": "HOST",
                    "clusters": [
                        {"cluster_id": cluster, "personality_id": "image-1"}
                        for cluster in ("cluster-1", "cluster-2")
                    ],
                }
            ],
            "9.1.0-123",
        ),
    )
    assert [entry["target_version"] for entry in expanded] == ["9.1.0-123", "9.1.0-123"]


def test_host_image_is_not_imported_when_its_patch_is_missing(workflow):
    orch, provider = workflow
    provider.find_bundle.return_value = None
    provider.client.get.return_value = {"domain": {"id": "domain-1"}}
    prepare = Mock()
    spec = {
        "type": "HOST",
        "skip_inapplicable": True,
        "options": {"cluster_id": "cluster-1"},
        "host_image": {},
    }

    with pytest.raises(ERROR, match="no matching PATCH bundle"):
        _run_sequence(orch, [spec], stage="image", prepare_host_image=prepare)

    prepare.assert_not_called()
    provider.create_upgrade.assert_not_called()


def test_missing_optional_resource_skips_before_depot_refresh(workflow):
    orch, provider = workflow
    provider.resolve_upgrade_resource = api.VcfUpgradeProvider.resolve_upgrade_resource.__get__(
        provider
    )
    provider.client.get.return_value = {"id": "domain-1", "vcenters": []}
    provider.sync_depot = Mock()

    result = _run_sequence(orch, [{"type": "VCENTER", "skip_inapplicable": True}], sync_depot=True)

    assert result["data"]["sequence"] == [
        {"component": "VCENTER", "reason": "the domain has no vCenter", "skipped": True}
    ]
    provider.sync_depot.assert_not_called()
    provider.find_bundle.assert_not_called()


def test_sequence_continues_when_component_without_bundle_is_absent(workflow):
    orch, provider = workflow
    provider.client.get.return_value = {"hcxManagers": []}
    provider.find_bundle.side_effect = lambda component, *_, **kw: (
        bundle(component=component) if component == "SDDC_MANAGER" else None
    )
    result = _run_sequence(
        orch,
        [{"type": component, "skip_inapplicable": True} for component in ("HCX", "SDDC_MANAGER")],
        "9.1.0-123",
    )
    results = {item["component"]: item for item in result["data"]["sequence"]}
    assert results["HCX"]["skipped"] is True
    assert results["SDDC_MANAGER"]["status"] == "COMPLETED"
    provider.create_upgrade.assert_called_once()


def test_started_component_keeps_its_live_target(workflow):
    orch, provider = workflow
    provider.active_bundle.return_value = bundle()
    provider.latest_bundle = Mock()
    provider.find_upgrade.return_value = {"id": "existing", "status": "IN_PROGRESS"}
    result = _run_sequence(orch, ["SDDC_MANAGER"], "latest")
    assert result["data"]["sequence"][0]["targetVersion"] == "9.1.0-123"
    provider.active_bundle.assert_called_once_with("domain-1", "SDDC_MANAGER", {})
    provider.find_bundle.assert_not_called()
    provider.latest_bundle.assert_not_called()
    provider.create_upgrade.assert_not_called()


def test_latest_bundle_picks_newest_build_of_component(provider):
    hcx_patch = bundle(version="9.1.0-300", component="HCX", bid="d")
    hcx_patch["components"][0]["imageType"] = "PATCH"
    hcx_install = bundle(version="9.2.0-100", component="HCX", bid="e")
    hcx_install["components"][0]["imageType"] = "INSTALL"
    provider.client.elements = Mock(
        return_value=[
            bundle(version="9.0.0-100", bid="a"),
            bundle(version="9.1.0-200", bid="b"),
            bundle(version="9.1.0-1000", bid="c"),
            hcx_patch,
            hcx_install,
        ]
    )
    assert provider.latest_bundle("SDDC_MANAGER", image_type="PATCH")["id"] == "c"
    assert provider.latest_bundle("HCX", image_type="PATCH")["id"] == "d"
    assert provider.latest_bundle("VCENTER", image_type="PATCH") is None


def test_explicit_latest_submits_the_resolved_bundle(workflow, monkeypatch):
    orch, provider = workflow
    selected = bundle(version="9.1.0-900", bid="latest-patch", status="PENDING")
    provider.find_bundle.return_value = selected
    provider.ensure_bundle_download = Mock(
        return_value={"bundleId": "latest-patch", "downloadStatus": "SUCCESSFUL", "changed": True}
    )
    monkeypatch.setattr(execution, "_orch", lambda **kwargs: orch)
    monkeypatch.setattr(execution, "_u", dict)
    result = execution.run("SDDC_MANAGER", "latest", "domain-1", schedule_for_later=False)
    assert result["data"]["sequence"][0]["targetVersion"] == "9.1.0-900"
    provider.find_bundle.assert_called_once_with("SDDC_MANAGER", "latest", image_type="PATCH")
    provider.ensure_bundle_download.assert_called_once_with(
        "SDDC_MANAGER", "latest", image_type="PATCH", bundle=selected
    )
    assert provider.create_upgrade.call_args.kwargs["bundle_id"] == "latest-patch"
    assert provider.create_upgrade.call_args.kwargs["target_version"] == "9.1.0-900"


def test_explicit_latest_refreshes_online_depot_before_selecting(workflow):
    orch, provider = workflow
    provider.find_bundle.return_value = None

    def refresh(*args):
        provider.find_bundle.return_value = bundle("9.2.0-100", bid="new-patch")

    provider.sync_depot = Mock(side_effect=refresh)
    result = _run_sequence(orch, ["SDDC_MANAGER"], "latest", sync_depot=True)
    assert result["data"]["sequence"][0]["bundleId"] == "new-patch"
    provider.sync_depot.assert_called_once()


def test_latest_plan_and_download_select_newest_matching_patch(provider):
    older = bundle("9.1.0-100", component="NSX_T_MANAGER", bid="older")
    latest = bundle("9.1.0-900", "PENDING", "NSX_T_MANAGER", "latest-patch")
    install = bundle("9.2.0-100", component="NSX_T_MANAGER", bid="install")
    install["components"][0]["imageType"] = "INSTALL"
    provider.client.elements.return_value = [older, latest, install, bundle("9.3.0-100")]
    provider.client.get.return_value = {
        "id": "domain-1",
        "nsxtCluster": {"id": "nsx-1", "vipFqdn": "nsx.test"},
    }
    with pytest.raises(ERROR, match="not downloaded successfully"):
        provider.plan("NSX_T_MANAGER", "latest", "domain-1", image_type="PATCH")
    provider.client.patch.return_value = {"id": "download-task"}
    assert (
        provider.ensure_bundle_download("NSX_T_MANAGER", "latest", image_type="PATCH")["bundleId"]
        == "latest-patch"
    )
    provider.client.patch.assert_called_once_with(
        "/v1/bundles/latest-patch", {"bundleDownloadSpec": {"downloadNow": True}}
    )
    latest["downloadStatus"] = "SUCCESSFUL"
    plan = provider.plan("NSX_T_MANAGER", "latest", "domain-1", image_type="PATCH")
    assert (plan["bundleId"], plan["targetVersion"]) == ("latest-patch", "9.1.0-900")


def _stage(orch, name, stage):
    return _run_sequence(orch, [{"type": name}], "9.1.0-123", stage=stage)


def test_host_sls_stages_use_discovered_personality(workflow, monkeypatch):
    orch, provider = workflow
    provider.create_upgrade.return_value = {
        "upgradeId": "upgrade-1",
        "draftModeUsed": True,
    }
    upload = Mock(return_value="uploaded-personality")
    prepare = Mock(return_value=upload)
    monkeypatch.setattr(execution, "_orch", lambda *args, **kwargs: orch)
    monkeypatch.setattr(execution, "_prepare_host_image", prepare)
    monkeypatch.setattr(execution, "_u", lambda: {})

    def run(stage, **kwargs):
        return execution.run(
            component_type="HOST",
            target_version="9.1.0-123",
            domain_id="domain-1",
            schedule_for_later=False,
            options={
                "cluster_id": "cluster-1",
            },
            host_image={"esx_version": "9.1.0-0.0.456"},
            skip_inapplicable=True,
            stage=stage,
            **kwargs,
        )

    assert run("image", dry_run=True)["changed"] is True
    upload.assert_not_called()
    with pytest.raises(ERROR, match="run the host image import step first"):
        run("precheck")
    provider.create_upgrade.assert_not_called()
    assert run("image")["changed"] is True
    provider.find_personality.return_value = "uploaded-personality"
    assert run("image")["changed"] is False
    upload.assert_called_once()
    assert run("validate")["changed"] is False
    run("precheck")
    assert provider.create_upgrade.call_args.kwargs["personality_id"] == "uploaded-personality"
    provider.execute_upgrade.assert_not_called()
    provider.find_upgrade.return_value = {
        "id": "upgrade-1",
        "status": "DRAFT",
        "resourceUpgradeSpecs": [{"personalitySpec": {"personalityId": "uploaded-personality"}}],
    }
    run("upgrade")
    provider.find_upgrade.return_value["status"] = "COMPLETED_WITH_SUCCESS"
    run("report")
    assert run("image")["changed"] is False
    provider.create_upgrade.assert_called_once()


def _host_selection(orch, provider, entry):
    provider.client.elements.return_value = [
        {"name": "first", "id": "id-1"},
        {"name": "second", "id": "id-2"},
    ]
    provider.find_personality.side_effect = {"existing": "resolved", "custom": "custom-id"}.get
    provider.create_upgrade.return_value = {"upgradeId": "upgrade-1", "draftModeUsed": True}
    _run_sequence(orch, [{"type": "HOST", **entry}], stage="precheck")
    created = provider.create_upgrade.call_args.kwargs
    return created["cluster_id"], created["personality_id"]


@pytest.mark.parametrize(
    "options,expected",
    [
        ({"cluster_id": "id-1", "personality_name": "existing"}, ("id-1", "resolved")),
        ({"cluster_name": "second", "personality_id": "explicit"}, ("id-2", "explicit")),
        (
            {"cluster_id": "id-1", "cluster_name": "unknown", "personality_id": "explicit"},
            ("id-1", "explicit"),
        ),
        (
            {"cluster_id": "id-1", "personality_id": "explicit", "personality_name": "unknown"},
            ("id-1", "explicit"),
        ),
        (
            {
                "cluster_id": None,
                "cluster_name": "second",
                "personality_id": None,
                "personality_name": "existing",
            },
            ("id-2", "resolved"),
        ),
    ],
)
def test_host_selectors_reach_payload_and_id_beats_name(workflow, options, expected):
    orch, provider = workflow
    assert _host_selection(orch, provider, {"host_image": {}, "options": options}) == expected
    provider.resolve_upgrade_resource.assert_called_once_with("domain-1", "HOST", expected[0])


def test_cluster_entry_selectors_replace_inherited_selectors(workflow):
    orch, provider = workflow
    entry = {
        "options": {"cluster_id": "id-1", "personality_id": "generic"},
        "clusters": [{"cluster_name": "second", "personality_name": "custom"}],
    }
    assert _host_selection(orch, provider, entry) == ("id-2", "custom-id")


@pytest.mark.parametrize(
    "base,override,expected",
    [
        ({"cluster_id": "a"}, {"cluster_name": "b"}, {"cluster_name": "b"}),
        ({"cluster_name": "a"}, {"cluster_id": "b"}, {"cluster_id": "b"}),
        ({"personality_id": "a"}, {"personality_name": "b"}, {"personality_name": "b"}),
        (
            {"cluster_id": "a", "personality_name": "p"},
            {"cluster_name": None},
            {"cluster_id": "a", "cluster_name": None, "personality_name": "p"},
        ),
        (
            {"parallel_upgrade": False},
            {"cluster_id": "b"},
            {"parallel_upgrade": False, "cluster_id": "b"},
        ),
    ],
)
def test_most_specific_layer_selector_replaces_inherited_forms(base, override, expected):
    assert orchestration.layer_options(base, override) == expected


@pytest.mark.parametrize("name", ["missing", "", " "])
def test_missing_personality_fails_before_host_operations(workflow, name):
    orch, provider = workflow
    entry = {"type": "HOST", "options": {"cluster_id": "id-1", "personality_name": name}}
    with pytest.raises(ERROR):
        _run_sequence(orch, [entry], stage="validate")
    provider.resolve_upgrade_resource.assert_not_called()


def test_resolve_cluster_name_in_selected_domain(provider):
    provider.client.elements.return_value = [
        {"name": "first", "id": "id-1"},
        {"name": "second", "id": "id-2"},
    ]
    assert provider.resolve_cluster_id("domain-1", "second") == "id-2"
    provider.client.elements.assert_called_once_with("/v1/clusters", {"domainId": "domain-1"})


@pytest.mark.parametrize(
    "name,clusters",
    [
        ("", []),
        ("missing", []),
        ("dup", [{"name": "dup", "id": "a"}, {"name": "dup", "id": "b"}]),
    ],
)
def test_cluster_name_must_match_one_cluster(provider, name, clusters):
    provider.client.elements.return_value = clusters
    with pytest.raises(ERROR):
        provider.resolve_cluster_id("domain-1", name)


def test_duplicate_personality_name_fails(provider):
    provider.client.elements.return_value = [
        {"personalityName": "desired", "personalityId": "p1"},
        {"personalityName": "desired", "personalityId": "p2"},
    ]
    with pytest.raises(ERROR, match="Multiple personalities"):
        provider.find_personality("desired")


def test_discovered_host_clusters_share_existing_personality(workflow, monkeypatch, tmp_path):
    _, provider = workflow
    provider.client.elements.return_value = [{"id": "c2"}, {"id": "c1"}]
    provider.find_personality.return_value = "shared-personality"
    provider.create_upgrade.return_value = {"upgradeId": "upgrade-1", "draftModeUsed": True}
    monkeypatch.setattr(execution, "__opts__", {"cachedir": str(tmp_path)}, raising=False)
    monkeypatch.setattr(execution, "_provider", Mock(return_value=provider))
    prepare = Mock()
    monkeypatch.setattr(execution, "_prepare_host_image", prepare)
    monkeypatch.setattr(execution, "_u", lambda: {})
    result = execution.run_host_clusters(
        target_version="9.1.0-123",
        domain_id="domain-1",
        schedule_for_later=False,
        options={"personality_name": "existing"},
    )
    assert [item["clusterId"] for item in result["data"]["clusters"]] == ["c1", "c2"]
    assert [
        (call.kwargs["cluster_id"], call.kwargs["personality_id"])
        for call in provider.create_upgrade.call_args_list
    ] == [("c1", "shared-personality"), ("c2", "shared-personality")]
    prepare.assert_not_called()


def test_host_state_upgrades_discovered_clusters_in_order(workflow, monkeypatch, tmp_path):
    monkeypatch.setattr(execution, "__opts__", {"cachedir": str(tmp_path)}, raising=False)
    _, provider = workflow
    provider.client.elements.return_value = [{"id": "c2"}, {"id": "c0"}, {"id": "c1"}]
    provider.assess_upgrade = Mock(
        side_effect=lambda _, domain, bundle, options, completed=False: Assessment(
            "COMPLETED" if completed or options["cluster_id"] == "c0" else "AVAILABLE", "preview"
        )
    )
    provider.create_upgrade.return_value = {
        "upgradeId": "upgrade-1",
        "draftModeUsed": True,
    }
    images = {}

    def prepare_image(_, profile, spec, bundle, name):
        def upload():
            images[name] = "personality-" + spec["options"]["cluster_id"]
            return images[name]

        return upload

    prepare = Mock(side_effect=prepare_image)
    provider.find_personality.side_effect = images.get
    monkeypatch.setattr(execution, "_provider", Mock(return_value=provider))
    monkeypatch.setattr(execution, "_prepare_host_image", prepare)
    monkeypatch.setattr(execution, "_u", lambda: {})
    monkeypatch.setattr(
        states,
        "__salt__",
        {"vcf_upgrade.run_host_clusters": execution.run_host_clusters},
        raising=False,
    )
    monkeypatch.setattr(states, "__opts__", {"test": True}, raising=False)
    args = {
        "domain_id": "workload",
        "target_version": "9.1.0-123",
        "profile": "site",
        "schedule_for_later": False,
    }
    preview = states.host_clusters_upgraded("hosts", **args)
    assert preview["result"] is None
    provider.create_upgrade.assert_not_called()
    assert not list(tmp_path.iterdir())

    states.__opts__["test"] = False
    prepare.reset_mock()
    result = states.host_clusters_upgraded("hosts", **args)
    assert result["result"] is True
    assert [cluster["clusterId"] for cluster in result["changes"]["clusters"]] == [
        "c0",
        "c1",
        "c2",
    ]
    assert "Skipped c0 (confirmed complete by preview)" in result["comment"]
    assert [
        (call.kwargs["cluster_id"], call.kwargs["personality_id"])
        for call in provider.create_upgrade.call_args_list
    ] == [("c1", "personality-c1"), ("c2", "personality-c2")]
    assert len(list(tmp_path.rglob("*.lock"))) == 1
    assert not list(tmp_path.rglob("*.json"))
    provider.client.elements.assert_called_with("/v1/clusters", {"domainId": "workload"})
    provider.management_domain_id.assert_not_called()
    provider.find_upgrade.side_effect = lambda domain, bundle, component, opts: (
        {
            "id": "existing",
            "status": "SUCCESS",
            "resourceUpgradeSpecs": [
                {"personalitySpec": {"personalityId": "personality-" + opts["cluster_id"]}}
            ],
        }
        if opts["cluster_id"] != "c0"
        else None
    )
    assert states.host_clusters_upgraded("hosts", **args)["changes"] == {}
    assert prepare.call_count == 2
    assert provider.create_upgrade.call_count == 2


@pytest.mark.parametrize("selector", [{"domain_id": "management"}, {"domain_name": "mgmt"}])
def test_host_state_skips_empty_explicit_domain(provider, monkeypatch, tmp_path, selector):
    monkeypatch.setattr(execution, "__opts__", {"cachedir": str(tmp_path)}, raising=False)
    provider.resolve_upgrade_resource = Mock(return_value="management")
    provider.client.elements.side_effect = lambda path, params=None: (
        [{"id": "management", "name": "mgmt"}] if path == "/v1/domains" else []
    )
    monkeypatch.setattr(execution, "_provider", Mock(return_value=provider))
    monkeypatch.setattr(execution, "_u", lambda: {})
    result = execution.run_host_clusters(
        target_version="9.1.0-123", schedule_for_later=False, **selector
    )
    assert result["changed"] is False
    assert result["data"]["clusters"] == []
    provider.client.elements.assert_called_with("/v1/clusters", {"domainId": "management"})


def test_host_image_failure_blocks_precheck_and_repeat_submission(workflow):
    orch, provider = workflow
    spec = {
        "type": "HOST",
        "options": {"cluster_id": "cluster-1"},
        "host_image": {"esx_version": "9.1.0-0.0.456"},
        "skip_inapplicable": True,
    }
    provider.assess_upgrade = Mock(return_value=Assessment("COMPLETED", "preview"))
    upload = Mock(side_effect=ERROR("upload outcome unknown"))
    prepare = Mock(return_value=upload)

    def import_image():
        return _run_sequence(orch, [spec], "9.1.0-123", stage="image", prepare_host_image=prepare)

    assert import_image()["changed"] is False
    prepare.assert_not_called()

    provider.assess_upgrade.return_value = Assessment("AVAILABLE", "preview")
    with pytest.raises(ERROR, match="upload outcome unknown"):
        import_image()
    provider.find_personality.side_effect = [
        ERROR("image submission outcome is unknown"),
        None,
    ]
    with pytest.raises(ERROR, match="image submission outcome is unknown"):
        import_image()
    with pytest.raises(ERROR, match="run the host image import step first"):
        _run_sequence(orch, [spec], "9.1.0-123", stage="precheck")
    upload.assert_called_once()
    provider.create_upgrade.assert_not_called()


@pytest.mark.parametrize("requested", [None, "9.1.0-0.20.456"])
def test_packaged_host_image_uses_bundle_and_imports_committed_image(
    provider, monkeypatch, requested
):
    provider.client.get.side_effect = [
        {
            "managedObjectReferenceId": "domain-c8",
            "vcenter": {"id": "registered-vcenter", "fqdn": "vc.test"},
        },
        bundle(component="HOST"),
    ]
    provider.client.post.return_value = {"id": "sddc-task"}
    provider.client.elements.return_value = [
        {"personalityName": "other-image", "personalityId": "unrelated"},
        {"personalityName": "esx-image-id", "personalityId": "personality-1"},
    ]
    opts = {
        "saltext.vcf": {
            "profiles": {
                "workload": {
                    "vcenter": {
                        "host": "vc.test",
                        "username": "vc-user",
                        "password": "secret",
                    }
                }
            }
        }
    }
    monkeypatch.setattr(execution, "__opts__", opts, raising=False)
    vc_get = Mock(
        side_effect=(
            [
                [{"version": "9.1.0-0.0.999"}, {"version": "9.1.0-0.20.456"}],
            ]
            if requested is None
            else []
        )
    )
    vc_get.side_effect = list(vc_get.side_effect) + [{"version": "older"}, []]
    provider.personality_upload_task = Mock(return_value=None)
    vc_post = Mock(side_effect=["draft-1", {"value": "vc-task"}])
    vc_put = Mock()
    vc_wait = Mock(return_value={"status": "SUCCEEDED"})
    monkeypatch.setattr(execution.vcenter, "api_get", vc_get)
    monkeypatch.setattr(execution.vcenter, "api_post", vc_post)
    monkeypatch.setattr(execution.vcenter, "api_put", vc_put)
    monkeypatch.setattr(execution.vcenter, "wait_for_task", vc_wait)
    order = Mock()
    order.attach_mock(vc_wait, "commit_finished")
    order.attach_mock(provider.client.post, "import_started")
    order.attach_mock(provider.client.wait_task, "import_finished")
    order.attach_mock(provider.client.elements, "personality_lookup")

    create_image = execution._prepare_host_image(
        provider,
        "workload",
        {
            "host_image": {"esx_version": requested},
            "options": {"cluster_id": "cluster-1"},
        },
        bundle(component="HOST"),
        "esx-image-id",
    )
    if requested is None:
        vc_get.assert_called_once_with(
            opts, "/api/esx/settings/depot-content/base-images", profile="workload"
        )
    else:
        vc_get.assert_not_called()
    vc_post.assert_not_called()
    assert create_image() == "personality-1"
    vc_put.assert_called_once_with(
        opts,
        "/api/esx/settings/clusters/domain-c8/software/drafts/draft-1/software/base-image",
        body={"version": "9.1.0-0.20.456"},
        profile="workload",
    )
    provider.client.post.assert_called_once_with(
        "/v1/personalities",
        {
            "name": "esx-image-id",
            "uploadMode": "REFERRED",
            "uploadSpecReferredMode": {
                "vCenterId": "registered-vcenter",
                "clusterId": "cluster-1",
            },
        },
    )
    assert [call[0] for call in order.mock_calls] == [
        "commit_finished",
        "import_started",
        "import_finished",
        "personality_lookup",
    ]


@pytest.mark.parametrize(
    "versions, match",
    [
        (["9.1.0-0.0.999"], "matches: none"),
        (
            ["9.1.0-0.10.456", "9.1.0-0.20.456"],
            "matches: 9.1.0-0.10.456, 9.1.0-0.20.456",
        ),
    ],
)
def test_host_image_discovery_requires_clear_match(monkeypatch, versions, match):
    monkeypatch.setattr(execution, "__opts__", {}, raising=False)
    monkeypatch.setattr(
        execution.esxi_vlcm,
        "depot_base_images",
        Mock(return_value=[{"version": version} for version in versions]),
    )
    with pytest.raises(ERROR, match=match):
        execution._host_image_version(None, "9.1.0.0-456", None)


def test_draft_component_runs_as_separate_steps(workflow):
    orch, obj = workflow
    obj.create_upgrade.return_value = {"upgradeId": "upgrade-1", "draftModeUsed": True}
    assert _stage(orch, "VCENTER", "validate")["changed"] is False
    obj.create_upgrade.assert_not_called()

    pre = _stage(orch, "VCENTER", "precheck")
    assert pre["data"]["sequence"][0]["status"] == "PRECHECK_COMPLETED"
    obj.create_upgrade.assert_called_once()
    obj.execute_upgrade.assert_not_called()
    obj.find_upgrade.return_value = {"id": "upgrade-1", "status": "DRAFT"}
    obj.find_precheck.return_value = "run-1"
    obj.precheck_status = Mock(return_value={"failed": False})
    assert not _stage(orch, "VCENTER", "precheck")["changed"]

    with pytest.raises(Exception, match="not upgraded yet"):
        _stage(orch, "VCENTER", "report")
    up = _stage(orch, "VCENTER", "upgrade")
    assert up["data"]["sequence"][0]["status"] == "UPGRADE_COMPLETED"
    obj.execute_upgrade.assert_called_once()
    obj.validate_post_upgrade.assert_not_called()

    obj.find_upgrade.return_value["status"] = "COMPLETED_WITH_SUCCESS"
    rep = _stage(orch, "VCENTER", "report")
    assert rep["data"]["sequence"][0]["status"] == "COMPLETED"
    obj.validate_post_upgrade.assert_called_once()
    obj.create_upgrade.assert_called_once()
    assert _stage(orch, "VCENTER", "report")["changed"] is False


def test_report_needs_explicit_domain_and_live_inventory(workflow):
    orch, provider = workflow
    with pytest.raises(ERROR, match="domain_id"):
        orch.sequence(_approved_components(["VCENTER"], "9.1.0-123"), stage="report")
    provider.resolve_upgrade_resource.side_effect = ERROR("unreachable")
    with pytest.raises(ERROR, match="unreachable"):
        _stage(orch, "VCENTER", "report")


def test_sddc_manager_precheck_step_never_creates_the_upgrade(workflow):
    orch, obj = workflow
    pre = _stage(orch, "SDDC_MANAGER", "precheck")
    assert pre["data"]["sequence"][0]["status"] == "PRECHECK_COMPLETED"
    obj.create_upgrade.assert_not_called()
    obj.find_precheck.return_value = "run-1"
    obj.precheck_status = Mock(return_value={"failed": False})
    _stage(orch, "SDDC_MANAGER", "upgrade")
    obj.find_upgrade.return_value = {
        "id": "upgrade-1",
        "status": "COMPLETED_WITH_SUCCESS",
    }
    obj.create_upgrade.assert_called_once()
    obj.start_precheck.assert_called_once()  # the upgrade step does not repeat the precheck
    assert _stage(orch, "SDDC_MANAGER", "report")["data"]["sequence"][0]["status"] == "COMPLETED"


DIRECT_FLOW = ["precheck", "create"]
DRAFT_FLOW = ["create", "precheck", "execute"]


def _vcenter_flow(orch, provider, draft_mode):
    provider.create_upgrade.side_effect = lambda **kwargs: {
        "upgradeId": "upgrade-1",
        "draftModeUsed": kwargs["draft_mode"] is not False,
    }
    order = Mock()
    order.attach_mock(provider.wait_precheck, "precheck")
    order.attach_mock(provider.create_upgrade, "create")
    order.attach_mock(provider.execute_upgrade, "execute")
    result = _run_sequence(orch, [{"type": "VCENTER", "draft_mode": draft_mode}])
    assert result["data"]["sequence"][0]["status"] == "COMPLETED"
    return [call[0] for call in order.mock_calls]


@pytest.mark.parametrize(
    "draft_mode,flow",
    [(None, DRAFT_FLOW), (True, DRAFT_FLOW), (False, DIRECT_FLOW), ("false", DIRECT_FLOW)],
)
def test_vcenter_draft_mode_selects_submission_flow(workflow, draft_mode, flow):
    orch, provider = workflow
    assert _vcenter_flow(orch, provider, draft_mode) == flow


@pytest.mark.parametrize("ctype", ["NSX_T_MANAGER", "HCX", "HOST"])
def test_only_vcenter_can_skip_the_draft(workflow, ctype):
    orch, provider = workflow
    with pytest.raises(ERROR, match="NSX, HCX and HOST require drafts"):
        _run_sequence(orch, [{"type": ctype, "draft_mode": False}], stage="validate")
    provider.create_upgrade.assert_not_called()


@pytest.mark.parametrize(
    "draft_mode,flow", [(None, DIRECT_FLOW), (False, DIRECT_FLOW), (True, DRAFT_FLOW)]
)
def test_vcenter_90_defaults_to_direct_submission(workflow, draft_mode, flow):
    orch, provider = workflow
    provider.manager_version.return_value = (9, 0)
    assert _vcenter_flow(orch, provider, draft_mode) == flow


@pytest.mark.parametrize("draft_mode", [None, False, True])
def test_vcenter_only_refreshes_the_default_after_manager_upgrade(workflow, draft_mode):
    orch, provider = workflow
    version = [(9, 0)]
    provider.manager_version.side_effect = lambda: version[0]

    def create(**kwargs):
        if kwargs["component_type"] == "SDDC_MANAGER":
            version[0] = (9, 1)
        return {"upgradeId": "upgrade-1", "draftModeUsed": kwargs["draft_mode"] is not False}

    provider.create_upgrade.side_effect = create
    _run_sequence(orch, ["SDDC_MANAGER", {"type": "VCENTER", "draft_mode": draft_mode}])
    assert provider.create_upgrade.call_args.kwargs["draft_mode"] is draft_mode
    if draft_mode is False:
        provider.execute_upgrade.assert_not_called()
    else:
        provider.execute_upgrade.assert_called_once()


def test_host_version_specific_payload_waits_for_manager_completion(workflow):
    orch, provider = workflow
    provider.manager_version.side_effect = lambda: (
        (9, 1) if provider.wait_upgrade.called else (9, 0)
    )
    provider.build_upgrade_payload = api.VcfUpgradeProvider.build_upgrade_payload.__get__(provider)
    provider.client.get.return_value = {"domain": {"id": "domain-1"}}
    result = _run_sequence(
        orch,
        [
            "SDDC_MANAGER",
            {
                "type": "HOST",
                "options": {
                    "cluster_id": "cluster-1",
                    "personality_id": "personality-1",
                    "esx_silence_vsan_hcl_during_upgrade": False,
                },
            },
        ],
    )
    assert [entry["status"] for entry in result["data"]["sequence"]] == ["COMPLETED", "COMPLETED"]
    assert provider.create_upgrade.call_args.kwargs["esx_silence_vsan_hcl_during_upgrade"] is False


def test_vcenter_default_change_to_direct_requires_timing(workflow):
    orch, provider = workflow
    provider.manager_version.side_effect = chain([(9, 1)], repeat((9, 0)))
    with pytest.raises(ERROR, match="direct submission requires schedule_for_later"):
        orch.sequence(
            [{"type": "VCENTER", "target_version": "9.1.0-123"}],
            domain_id="domain-1",
            create_only=True,
        )
    provider.create_upgrade.assert_not_called()


def test_vcenter_direct_precheck_failure_never_starts_upgrade(workflow):
    orch, obj = workflow
    obj.wait_precheck.return_value = {"failed": True, "issues": []}
    with pytest.raises(ERROR, match="Precheck failed"):
        _run_sequence(orch, [{"type": "VCENTER", "draft_mode": False}], "9.1.0-123")
    obj.create_upgrade.assert_not_called()


@pytest.mark.parametrize(
    "status,stage,match",
    [
        ("DRAFT", "precheck", "draft_mode=False conflicts"),
        ("DRAFT", "upgrade", "draft_mode=False conflicts"),
        ("DRAFT", "all", "draft_mode=False conflicts"),
        ("PENDING", "precheck", "cannot confirm its precheck state"),
    ],
)
def test_vcenter_direct_mode_rejects_recovered_upgrade(workflow, status, stage, match):
    orch, provider = workflow
    provider.find_upgrade.return_value = {"id": "upgrade-1", "status": status}
    with pytest.raises(ERROR, match=match):
        _run_sequence(orch, [{"type": "VCENTER", "draft_mode": False}], stage=stage)
    provider.start_precheck.assert_not_called()
    provider.execute_upgrade.assert_not_called()


def test_vcenter_direct_upgrade_monitors_an_existing_pending_submission(workflow):
    orch, provider = workflow
    provider.find_upgrade.return_value = {"id": "upgrade-1", "status": "PENDING"}

    result = _run_sequence(orch, [{"type": "VCENTER", "draft_mode": False}], stage="upgrade")

    assert result["data"]["sequence"][0]["status"] == "UPGRADE_COMPLETED"
    provider.wait_upgrade.assert_called_once()
    provider.start_precheck.assert_not_called()
    provider.create_upgrade.assert_not_called()
    provider.execute_upgrade.assert_not_called()


def test_upgrade_step_alone_still_prechecks_first(workflow):
    orch, obj = workflow
    obj.create_upgrade.return_value = {"upgradeId": "upgrade-1", "draftModeUsed": True}
    _stage(orch, "VCENTER", "upgrade")
    obj.start_precheck.assert_called_once()
    obj.execute_upgrade.assert_called_once()


def test_unknown_stage_rejected(workflow):
    orch, _obj = workflow
    with pytest.raises(Exception, match="Unsupported stage"):
        _stage(orch, "VCENTER", "bogus")


def test_direct_workflow_checks_applicability_without_skip_flag(workflow):
    orch, obj = workflow
    obj.assess_upgrade = Mock(return_value=Assessment("BLOCKED", "manager compatibility"))
    with pytest.raises(ERROR, match="BLOCKED"):
        _run_sequence(orch, ["SDDC_MANAGER"])
    obj.create_upgrade.assert_not_called()


def test_sequence_runs_in_fixed_component_order(workflow):
    orch, _obj = workflow
    host = {"type": "HOST", "options": {"cluster_id": "c1", "personality_id": "p1"}}
    expanded = orch._expand(
        _approved_components([host, "VCENTER", "NSX_T_MANAGER", "SDDC_MANAGER"], "9.1.0-123"),
    )
    assert [spec["type"] for spec in expanded] == [
        "SDDC_MANAGER",
        "NSX_T_MANAGER",
        "VCENTER",
        "HOST",
    ]


def test_same_type_entries_keep_their_given_order(workflow):
    orch, _obj = workflow
    expanded = orch._expand(
        [
            {
                "type": "HOST",
                "target_version": "9.1.0-123",
                "clusters": [
                    {"cluster_id": "c2", "personality_id": "p"},
                    {"cluster_id": "c1", "personality_id": "p"},
                ],
            },
            {"type": "SDDC_MANAGER", "target_version": "9.1.0-123"},
        ],
    )
    assert [spec["name"] for spec in expanded] == ["SDDC_MANAGER", "HOST:c2", "HOST:c1"]


def test_failed_precheck_never_executes_or_recreates(workflow):
    orch, obj = workflow
    obj.create_upgrade.return_value["draftModeUsed"] = True
    obj.wait_precheck.side_effect = ERROR("precheck failed")
    obj.find_upgrade.side_effect = [None, None, {"status": "DRAFT", "id": "upgrade-1"}]
    obj.find_precheck.side_effect = [None, "run-1"]
    obj.precheck_status = Mock(return_value={"failed": False})
    for _ in range(2):
        with pytest.raises(ERROR, match="precheck failed"):
            _full_upgrade(orch, "NSX_T_MANAGER", "9.1.0-123")
    obj.execute_upgrade.assert_not_called()
    obj.create_upgrade.assert_called_once()
    obj.start_precheck.assert_called_once()


def test_failed_draft_precheck_rerun_starts_fresh_on_same_upgrade(workflow):
    orch, provider = workflow
    provider.create_upgrade.return_value["draftModeUsed"] = True
    provider.wait_precheck.return_value = {
        "failed": True,
        "issues": [{"validationName": "NSX-T Backup Configuration"}] * 2,
    }
    with pytest.raises(ERROR) as error:
        _stage(orch, "NSX_T_MANAGER", "precheck")
    assert str(error.value).count("NSX-T Backup Configuration") == 1

    provider.find_upgrade.return_value = {"status": "DRAFT", "id": "upgrade-1"}
    provider.find_precheck.return_value = "run-1"
    provider.precheck_status = Mock(
        return_value={"failed": True, "status": "COMPLETED_WITH_FAILURE"}
    )
    provider.start_precheck.return_value = {"checkSetId": "run-2"}
    provider.wait_precheck.return_value = {"failed": False}
    result = _stage(orch, "NSX_T_MANAGER", "precheck")
    assert result["data"]["sequence"][0]["status"] == "PRECHECK_COMPLETED"
    assert provider.wait_precheck.call_args.args[0] == "run-2"
    assert provider.start_precheck.call_args.args[0] == "upgrade-1"
    provider.create_upgrade.assert_called_once()
    provider.execute_upgrade.assert_not_called()


def test_partial_draft_precheck_failure_keeps_running_check_set(workflow):
    orch, obj = workflow
    obj.create_upgrade.return_value["draftModeUsed"] = True
    obj.wait_precheck.return_value = {"status": "IN_PROGRESS", "failed": True}
    obj.find_upgrade.side_effect = [None, None, {"status": "DRAFT", "id": "upgrade-1"}]
    obj.find_precheck.side_effect = [None, "run-1"]
    obj.precheck_status = Mock(return_value={"failed": True, "status": "IN_PROGRESS"})
    for _ in range(2):
        with pytest.raises(ERROR, match="Precheck failed"):
            _stage(orch, "NSX_T_MANAGER", "precheck")

    obj.start_precheck.assert_called_once()
    obj.execute_upgrade.assert_not_called()


def test_all_sequence_specs_validated_before_creation(workflow):
    orch, obj = workflow
    with pytest.raises(ERROR, match="HOST requires"):
        _run_sequence(orch, ["SDDC_MANAGER", "HOST"], "9.1.0-123")
    obj.create_upgrade.assert_not_called()


def test_host_expansion_discards_display_name_and_keeps_cluster_identity(workflow):
    orch, _obj = workflow
    result = orch._expand(
        _approved_components(
            [
                {
                    "type": "HOST",
                    "clusters": [
                        {"name": "friendly", "cluster_id": "c-1", "personality_id": "p-1"}
                    ],
                }
            ],
            "9.1.0-123",
        ),
    )
    assert result[0]["name"] == "HOST:c-1"
    assert "name" not in result[0]["options"]


@pytest.mark.parametrize("read_only", [{"dry_run": True}, {"stage": "validate"}])
def test_read_only_runs_do_not_write_or_submit(workflow, tmp_path, read_only):
    orch, obj = workflow
    _run_sequence(orch, ["SDDC_MANAGER"], "9.1.0-123", **read_only)
    assert not list(tmp_path.iterdir())
    obj.create_upgrade.assert_not_called()


def test_state_test_mode_reports_none_and_does_not_monitor(monkeypatch):
    called = Mock(
        return_value={
            "changed": True,
            "comment": "would change",
            "data": {"id": "plan"},
        }
    )
    monitor = Mock()
    monkeypatch.setattr(states, "__opts__", {"test": True}, raising=False)
    monkeypatch.setattr(
        states,
        "__salt__",
        {"vcf_upgrade.run": called, "vcf_upgrade.wait_for_upgrade": monitor},
        raising=False,
    )
    assert states.upgraded("test")["result"] is None
    assert called.call_args.kwargs["dry_run"] is True
    assert states.upgrade_monitored("test", "upgrade-1")["result"] is None
    monitor.assert_not_called()


def test_execution_run_is_wired_to_workflow(monkeypatch, workflow):
    orch, obj = workflow
    monkeypatch.setattr(execution, "_orch", lambda *a, **kw: orch)
    monkeypatch.setattr(
        execution,
        "_u",
        lambda: {
            "target_release": "9.1.0.0",
            "domain_id": "domain-1",
            "schedule_for_later": False,
        },
    )
    assert (
        execution.run(component_type="SDDC_MANAGER", target_version="9.1.0-123")["changed"] is True
    )
    obj.create_upgrade.assert_called_once()


class SimulatedSddc:
    """Exercise the real transport/provider/orchestrator together without network calls."""

    def __init__(self):
        self.upgrades = {}
        self.prechecked = set()
        self.calls = []
        self.components = ["SDDC_MANAGER", "NSX_T_MANAGER", "VCENTER", "HOST"]
        self.bundles = {
            component: bundle(component=component, bid=component) for component in self.components
        }
        self.sddc_target = "9.1.0.0.456"
        self.sddc_release = "9.1.0.0"
        self.sddc_version = "9.1.0.0-456"
        self.bundles["SDDC_MANAGER"]["components"][0]["toVersion"] = self.sddc_target
        self.release_catalog = []
        self.bundle_download_result = "SUCCESSFUL"

    def request(self, method, url, **kwargs):  # pylint: disable=too-many-return-statements
        from urllib.parse import urlsplit

        path = urlsplit(url).path
        body = kwargs.get("json")
        self.calls.append((method, path, deepcopy(body)))
        if path == "/v1/tokens":
            return response(data={"accessToken": "test-token"})
        assert kwargs["headers"]["Authorization"] == "Bearer test-token"
        if method == "GET":
            complete = {
                detail["bundleId"]
                for detail in self.upgrades.values()
                if detail["status"] == "COMPLETED_WITH_SUCCESS"
            }
            if path == "/v1/sddc-manager/upgradables":
                return response(
                    data={
                        "elements": [
                            {"sddcManagerBundle": {"id": bid}, "applicabilityStatus": "APPLICABLE"}
                            for bid in self.bundles
                            if bid not in complete
                        ]
                    }
                )
            if path == "/v1/bundles/domains/domain-1":
                return response(
                    data={
                        "elements": [
                            dict(
                                item,
                                applicabilityStatus="SUCCESS" if bid in complete else "AVAILABLE",
                            )
                            for bid, item in self.bundles.items()
                        ]
                    }
                )
            if path == "/v1/upgradables/domains/domain-1/nsxt":
                return response(
                    data={
                        "domainId": "domain-1",
                        "bundleId": "NSX_T_MANAGER",
                        "nsxtManagerCluster": {
                            "id": "nsx-1",
                            "upgradeStatus": (
                                "COMPLETED" if "NSX_T_MANAGER" in complete else "AVAILABLE"
                            ),
                        },
                    }
                )
            if path == "/v1/upgrades/preview":
                bid = kwargs["params"]["bundleId"]
                return response(
                    data={
                        "domain": {"id": "domain-1"},
                        "bundle": {"id": bid},
                        "upgradeItems": (
                            []
                            if bid in complete
                            else [{"bundleComponentType": "ESX_HOST", "resourceId": "host-1"}]
                        ),
                    }
                )
            if path == "/v1/domains":
                return response(
                    data={"elements": [{"id": "domain-1", "name": "mgmt", "type": "MANAGEMENT"}]}
                )
            if path == "/v1/domains/domain-1":
                return response(
                    data={
                        "id": "domain-1",
                        "status": "ACTIVE",
                        "nsxtCluster": {"id": "nsx-1", "vipFqdn": "nsx.test"},
                        "vcenters": [{"id": "vc-1", "fqdn": "vc.test"}],
                    }
                )
            if path == "/v1/bundles":
                return response(data={"elements": list(self.bundles.values())})
            if path == "/v1/releases/vcf/release-components":
                assert kwargs["params"]["imageType"] == "PATCH"
                return response(data={"elements": self.release_catalog})
            if path.startswith("/v1/bundles/"):
                return response(data=self.bundles[path.rsplit("/", 1)[-1]])
            if path == "/v1/clusters/cluster-1":
                return response(
                    data={
                        "domain": {"id": "domain-1"},
                        "status": "ACTIVE",
                        "hosts": [{"id": "host-1"}],
                    }
                )
            if path == "/v1/hosts/host-1":
                return response(
                    data={
                        "esxiVersion": "9.1.0-0.0.456",
                        "configurationStatus": "ACTIVE",
                    }
                )
            if path == "/v1/nsxt-clusters/nsx-1":
                return response(data={"version": "9.1.0.0-456", "status": "STABLE"})
            if path == "/v1/vcenters/vc-1":
                return response(data={"version": "9.1.0.0-456"})
            if path == "/v1/sddc-managers":
                return response(
                    data={
                        "elements": [
                            {
                                "domain": {"id": "domain-1"},
                                "fqdn": "manager.test",
                                "version": self.sddc_version,
                            }
                        ]
                    }
                )
            if path == "/v1/system/upgradables":
                return response(
                    data={
                        "elements": [
                            {
                                "bundleId": ctype,
                                "resource": {"resourceId": "domain-1", "type": "DOMAIN"},
                                "status": "AVAILABLE",
                            }
                            for ctype in self.components
                            if ctype not in complete
                        ]
                    }
                )
            if path == "/v1/tasks":
                return response(data={"elements": []})
            if path == "/v1/system/check-sets":
                return response(data=[])
            if path == "/v1/upgrades":
                return response(data={"elements": list(self.upgrades.values())})
            if path.startswith("/v1/upgrades/"):
                return response(data=self.upgrades[path.rsplit("/", 1)[-1]])
            if path.startswith("/v1/system/check-sets/run-"):
                return response(data={"status": "COMPLETED", "validationResult": {}})
        if method == "POST":
            if path == "/v1/upgrades":
                bundle = self.bundles[body["bundleId"]]
                component = bundle["components"][0]
                if component["type"] == "SDDC_MANAGER":
                    self.sddc_version = component["toVersion"]
                uid = "upgrade-" + str(len(self.upgrades))
                self.upgrades[uid] = {
                    **body,
                    "vcenterUpgradeUserInputSpec": (
                        body.get("vcenterUpgradeUserInputSpecs") or [{}]
                    )[0],
                    "nsxtUpgradeUserInputSpec": (body.get("nsxtUpgradeUserInputSpecs") or [{}])[0],
                    "id": uid,
                    "status": "DRAFT" if body["draftMode"] else "COMPLETED_WITH_SUCCESS",
                }
                return response(
                    202,
                    {
                        "id": uid,
                        "resources": [{"type": "UPGRADE_ID", "resourceId": uid}],
                    },
                )
            if path == "/v1/system/check-sets/queries":
                resource = body["domains"][0]["resources"][0]
                if resource["resourceType"] == "SDDC_MANAGER":
                    assert resource["resourceTargetVersion"] == self.sddc_target
                    return response(
                        data={
                            "queryId": "query-1",
                            "resources": [
                                {
                                    "resourceId": "domain-1",
                                    "resourceName": "mgmt",
                                    "resourceType": "DOMAIN",
                                    "checkSets": [{"checkSetId": "compatibility"}],
                                },
                                {
                                    "resourceId": resource["resourceId"],
                                    "resourceType": "SDDC_MANAGER",
                                    "resourceName": "manager.test",
                                    "domain": {
                                        "domainId": "domain-1",
                                        "domainName": "mgmt",
                                        "domainType": "MANAGEMENT",
                                    },
                                    "checkSets": [],
                                },
                            ],
                        }
                    )
                return response(
                    data={
                        "queryId": "query-1",
                        "resources": [
                            {
                                "resourceId": resource.get("resourceId", "resource-1"),
                                "resourceName": "test",
                                "resourceType": resource["resourceType"],
                                "checkSets": [{"checkSetId": "selected-1"}],
                            }
                        ],
                    }
                )
            if path == "/v1/system/check-sets":
                # SDDC Manager prechecks run before any upgrade exists.
                uid = body.get("contextVariables", body["metadata"]).get("upgradeId")
                if uid:
                    assert body["resources"][0]["checkSets"] == [{"checkSetId": "selected-1"}]
                    self.prechecked.add(uid)
                else:
                    assert body["metadata"]["targetVersion"] == self.sddc_release
                    assert body["resources"] == [
                        {
                            "resourceId": "manager.test",
                            "resourceType": "SDDC_MANAGER",
                            "resourceName": "manager.test",
                            "domain": {
                                "domainId": "domain-1",
                                "domainName": "mgmt",
                                "domainType": "MANAGEMENT",
                            },
                            "checkSets": [{}],
                        }
                    ]
                return response(202, {"id": "run-1"})
        if method == "PATCH" and path.startswith("/v1/bundles/"):
            assert body == {"bundleDownloadSpec": {"downloadNow": True}}
            self.bundles[path.rsplit("/", 1)[-1]]["downloadStatus"] = self.bundle_download_result
            return response(202, {"id": "download-task"})
        if method == "PATCH" and path.startswith("/v1/upgrades/"):
            uid = path.rsplit("/", 1)[-1]
            assert uid in self.prechecked, "Draft execution must follow prechecks"
            self.upgrades[uid]["status"] = "COMPLETED_WITH_SUCCESS"
            return response(data=self.upgrades[uid])
        raise AssertionError(f"Unexpected API request: {method} {path}")


@pytest.mark.parametrize("selector", [{"domain_id": "domain-1"}, {"domain_name": "mgmt"}])
def test_real_transport_whole_sequence_and_idempotent_rerun(tmp_path, selector):
    server = SimulatedSddc()
    obj = api.VcfUpgradeProvider("manager.test", "u", "p")
    obj.client.session.request = server.request
    orch = orchestration.VcfUpgradeOrchestrator(obj, cachedir=tmp_path)
    sequence = [
        "SDDC_MANAGER",
        "NSX_T_MANAGER",
        "VCENTER",
        {
            "type": "HOST",
            "clusters": [
                {
                    "name": "management",
                    "cluster_id": "cluster-1",
                    "personality_id": "image-1",
                }
            ],
        },
    ]
    sequence = _approved_components(sequence, "9.1.0-123")
    assert orch.sequence(sequence, **selector)["changed"] is True
    assert len(server.upgrades) == 4
    assert len(server.prechecked) == 3
    assert orch.sequence(sequence, **selector)["changed"] is False
    assert (
        sum(method == "POST" and path == "/v1/upgrades" for method, path, body in server.calls) == 4
    )
    assert len(list(tmp_path.rglob("*.lock"))) == 1
    assert not list(tmp_path.rglob("*.json"))
    assert sum(path == "/v1/domains" for _, path, _ in server.calls) == (
        2 if "domain_name" in selector else 0
    )


@pytest.mark.parametrize("outcome", ["missing-patch", "download-failed", "downloaded"])
def test_sddc_manager_upgrade_requires_a_catalog_patch_and_successful_download(
    tmp_path, monkeypatch, sddc_manager_patch_catalog, outcome
):
    patch, routes = sddc_manager_patch_catalog
    server = SimulatedSddc()
    server.bundles = {item["id"]: item for item in routes["/v1/bundles"]}
    server.release_catalog = routes["/v1/releases/vcf/release-components"]
    server.sddc_target = "9.0.2.0-25151285"
    server.sddc_release = "9.0.2.0"
    server.sddc_version = "9.0.0.0.24703748"
    if outcome == "missing-patch":
        del server.bundles[patch["id"]]
    elif outcome == "download-failed":
        server.bundle_download_result = "FAILED"
    provider = api.VcfUpgradeProvider("manager.test", "u", "p")
    provider.client.session.request = server.request
    orch = orchestration.VcfUpgradeOrchestrator(provider, cachedir=tmp_path)
    monkeypatch.setattr(execution, "_orch", lambda **kwargs: orch)
    monkeypatch.setattr(execution, "_u", dict)
    monkeypatch.setattr(states, "__opts__", {}, raising=False)
    monkeypatch.setattr(states, "__salt__", {"vcf_upgrade.run": execution.run}, raising=False)
    args = {
        "component_type": "SDDC_MANAGER",
        "target_version": "9.0.2.0.25151285",
        "domain_id": "domain-1",
        "schedule_for_later": False,
        "skip_inapplicable": True,
    }

    validation = states.component_validated("validate", **args)
    if outcome == "missing-patch":
        assert validation["result"] is False
        assert "no matching PATCH bundle" in validation["comment"]
        assert not any(method == "PATCH" for method, _, _ in server.calls)
        assert not server.upgrades
        return

    assert validation["result"] is True
    precheck = states.component_prechecked("precheck", **args)
    assert not server.upgrades
    download = ("PATCH", f"/v1/bundles/{patch['id']}")
    operations = [(method, path) for method, path, _ in server.calls]
    writes = [
        (method, path)
        for method, path in operations
        if method in {"PATCH", "POST"} and path != "/v1/tokens"
    ]

    if outcome == "download-failed":
        assert precheck["result"] is False
        assert "download ended with FAILED" in precheck["comment"]
        assert writes == [download]
        return

    assert precheck["result"] is True
    assert writes == [
        download,
        ("POST", "/v1/system/check-sets/queries"),
        ("POST", "/v1/system/check-sets"),
    ]
    assert ("GET", download[1]) in operations[
        operations.index(download) + 1 : operations.index(("POST", "/v1/system/check-sets/queries"))
    ]
    assert states.component_upgraded("upgrade", **args)["result"] is True
    (upgrade,) = server.upgrades.values()
    assert upgrade["bundleId"] == patch["id"]
    assert upgrade["resourceUpgradeSpecs"][0]["toVersion"] == server.sddc_target
    assert server.sddc_version == server.sddc_target
    completed_status = upgrade["status"]
    upgrade["status"] = "IN_PROGRESS"
    active = provider.active_bundle("domain-1", "SDDC_MANAGER", {})
    assert active["id"] == patch["id"]
    assert api.bundle_target_version(active) == server.sddc_target
    upgrade["status"] = completed_status
    assert states.component_reported("report", **args)["result"] is True

    # Later reads can expose the explicit image type. The completed upgrade must still match.
    patch["components"][0]["imageType"] = "PATCH"
    assert states.component_reported("report", **args)["result"] is True
    rerun = states.component_upgraded("upgrade", **args)
    assert rerun["result"] is True
    assert rerun["changes"] == {}
    assert len(server.upgrades) == 1


def test_inventory_version_layouts():
    assert api._version_match("9.1.0.0-456", "9.1.0-0.0.456")
    assert api._version_match("9.1.0-456", "9.1.0.0.456")
    assert not api._version_match("9.1.0-456", "9.1.0.0.999")


def test_domain_name_match_is_exact(provider):
    provider.client.elements.return_value = [
        {"id": "other", "name": "Workload"},
        {"id": "selected", "name": "workload"},
    ]
    assert provider.resolve_domain_id(domain_name="workload") == "selected"


def test_explicit_domain_id_bypasses_name_lookup(provider):
    assert provider.resolve_domain_id("domain-1", "unknown-name") == "domain-1"
    with pytest.raises(ERROR, match="valid domain_id"):
        provider.resolve_domain_id("", "workload")
    provider.client.elements.assert_not_called()


@pytest.mark.parametrize(
    "name,domains,match",
    [
        (None, [], "nonempty domain_name"),
        (" ", [], "nonempty domain_name"),
        ("missing", [{"id": "d1", "name": "other"}], "found 0"),
        (
            "duplicate",
            [{"id": "d1", "name": "duplicate"}, {"id": "d2", "name": "duplicate"}],
            "found 2",
        ),
    ],
)
def test_unresolved_shared_domain_blocks_entire_sequence(workflow, name, domains, match):
    orch, provider = workflow
    provider.client.elements.return_value = domains
    provider.sync_depot = Mock()
    specs = _approved_components(["SDDC_MANAGER", "VCENTER"], "9.1.0-123")
    with pytest.raises(ERROR, match=match):
        orch.sequence(specs, domain_name=name, sync_depot=True)
    provider.sync_depot.assert_not_called()
    provider.find_bundle.assert_not_called()
    provider.start_precheck.assert_not_called()
    provider.create_upgrade.assert_not_called()


@pytest.mark.parametrize("component", ["VCENTER", "HOST"])
def test_component_workflows_accept_shared_domain_name(workflow, monkeypatch, component):
    orch, provider = workflow
    provider.client.elements.return_value = [{"id": "d1", "name": "workload"}]
    monkeypatch.setattr(execution, "_orch", lambda **kwargs: orch)
    monkeypatch.setattr(execution, "_u", lambda: {"domain_name": "workload"})
    options = {"cluster_id": "c1", "personality_id": "p1"} if component == "HOST" else {}
    result = execution.run(component, "9.1.0-123", stage="validate", options=options)
    assert result["data"]["sequence"][0]["domainId"] == "d1"
    provider.resolve_upgrade_resource.assert_called_once_with(
        "d1", component, options.get("cluster_id")
    )


def test_shared_domain_id_takes_precedence_for_entire_sequence(workflow, monkeypatch):
    orch, provider = workflow
    monkeypatch.setattr(execution, "_orch", lambda **kwargs: orch)
    monkeypatch.setattr(execution, "_u", lambda: {"domain_id": "shared", "domain_name": "ignored"})
    specs = _approved_components(["SDDC_MANAGER", "VCENTER"], "9.1.0-123")
    result = execution.run_sequence(specs, dry_run=True)
    assert [entry["domainId"] for entry in result["data"]["sequence"]] == ["shared", "shared"]
    provider.client.elements.assert_not_called()


def test_entry_domain_selector_does_not_change_shared_domain(workflow):
    orch, _ = workflow
    entries = _approved_components([{"type": "VCENTER", "domain_id": "other"}], "9.1.0-123")
    result = orch.sequence(entries, domain_id="domain-1", dry_run=True)
    assert result["data"]["sequence"][0]["domainId"] == "domain-1"


def test_shared_domain_name_is_resolved_once_for_entire_sequence(workflow):
    orch, provider = workflow
    provider.client.elements.return_value = [{"id": "workload-id", "name": "workload"}]
    specs = _approved_components(["SDDC_MANAGER", "VCENTER"], "9.1.0-123")
    result = orch.sequence(specs, domain_name="workload", dry_run=True)
    assert [entry["domainId"] for entry in result["data"]["sequence"]] == [
        "workload-id",
        "workload-id",
    ]
    provider.client.elements.assert_called_once_with("/v1/domains")


def test_call_domain_name_takes_precedence_over_pillar_selector(workflow, monkeypatch):
    orch, provider = workflow
    provider.client.elements.return_value = [{"id": "workload-id", "name": "workload"}]
    monkeypatch.setattr(execution, "_orch", lambda **kwargs: orch)
    monkeypatch.setattr(execution, "_u", lambda: {"domain_id": "management-id"})
    result = execution.run("VCENTER", "9.1.0-123", domain_name="workload", stage="validate")
    assert result["data"]["sequence"][0]["domainId"] == "workload-id"


def test_standalone_precheck_accepts_shared_domain_name(workflow, monkeypatch):
    orch, provider = workflow
    provider.client.elements.return_value = [{"id": "d1", "name": "workload"}]
    monkeypatch.setattr(execution, "_orch", lambda **kwargs: orch)
    monkeypatch.setattr(execution, "_u", lambda: {"domain_name": "workload"})
    execution.start_precheck(None, bundle_id="bundle-1", component_type="SDDC_MANAGER")
    provider.start_precheck.assert_called_once_with(None, "d1", "bundle-1", "SDDC_MANAGER")


def test_standalone_draft_creation_and_execution_accept_shared_domain_name(workflow, monkeypatch):
    orch, provider = workflow
    provider.client.elements.return_value = [{"id": "d1", "name": "workload"}]
    provider.create_upgrade.return_value = {"upgradeId": "upgrade-1", "draftModeUsed": True}
    monkeypatch.setattr(execution, "_orch", lambda **kwargs: orch)
    monkeypatch.setattr(execution, "_u", lambda: {"domain_name": "workload"})
    execution.create_upgrade("VCENTER", target_version="9.1.0-123")
    assert provider.create_upgrade.call_args.kwargs["domain_id"] == "d1"

    provider.find_upgrade.return_value = {"id": "upgrade-1", "status": "DRAFT"}
    execution.execute_upgrade(
        "upgrade-1", schedule_for_later=False, component_type="VCENTER", target_version="9.1.0-123"
    )
    provider.start_precheck.assert_called_once_with(
        "upgrade-1", "d1", "bundle-1", "VCENTER", resource_id="resource-1"
    )
    provider.execute_upgrade.assert_called_once_with("upgrade-1", False, None)


def test_standalone_plan_accepts_shared_domain_name(provider, monkeypatch):
    provider.client.elements.return_value = [{"id": "d1", "name": "workload"}]
    provider.find_bundle = Mock(return_value=bundle(component="VCENTER"))
    provider.resolve_upgrade_resource = Mock(return_value="vc.test")
    monkeypatch.setattr(execution, "_provider", lambda **kwargs: provider)
    monkeypatch.setattr(execution, "_u", lambda: {"domain_name": "workload"})
    assert execution.plan("VCENTER", "9.1.0-123", image_type="PATCH")["domainId"] == "d1"


def test_postcondition_rejects_unhealthy_domain_even_with_matching_version(provider):
    provider.client.get.side_effect = [{"status": "ERROR"}, bundle()]
    provider.client.elements.return_value = [{"domain": {"id": "domain-1"}, "version": "9.1.0-456"}]
    assert not provider.validate_post_upgrade("domain-1", "SDDC_MANAGER", bundle_id="bundle-1")[
        "healthy"
    ]


def _nsx_domain_provider(provider, version="9.1.1.0100.25762940"):
    provider.client.get.side_effect = lambda path: (
        {"status": "ACTIVE", "nsxtCluster": {"id": "nsx-1"}}
        if path.startswith("/v1/domains/")
        else {"version": version, "status": "ACTIVE"}
    )
    return provider


def test_nsx_mp_only_skips_system_version_but_keeps_status_checks(provider):
    _nsx_domain_provider(provider)
    full = provider.validate_post_upgrade(
        "domain-1", "NSX_T_MANAGER", "9.1.2.0.25929667", check_version=True
    )
    mp_only = provider.validate_post_upgrade(
        "domain-1", "NSX_T_MANAGER", "9.1.2.0.25929667", check_version=False
    )
    assert full["healthy"] is False and full["versionChecked"] is True
    assert mp_only["healthy"] is True and mp_only["versionChecked"] is False


def test_nsx_mp_only_still_fails_on_unhealthy_status(provider):
    provider.client.get.side_effect = lambda path: (
        {"status": "ACTIVE", "nsxtCluster": {"id": "nsx-1"}}
        if path.startswith("/v1/domains/")
        else {"version": "x", "status": "DEGRADED"}
    )
    assert not provider.validate_post_upgrade(
        "domain-1", "NSX_T_MANAGER", "9.1.2.0.25929667", check_version=False
    )["healthy"]


def test_health_skips_version_only_for_nsx_without_datapath(workflow):
    orch, obj = workflow
    plan = {"domainId": "domain-1", "bundleId": "bundle-1", "targetVersion": "9.1.2-1"}
    orch._health(plan, "NSX_T_MANAGER", {})
    assert obj.validate_post_upgrade.call_args.kwargs["check_version"] is False
    orch._health(plan, "NSX_T_MANAGER", {"nsx_datapath_appliance_upgrade": True})
    assert obj.validate_post_upgrade.call_args.kwargs["check_version"] is True
    orch._health(plan, "VCENTER", {})
    assert obj.validate_post_upgrade.call_args.kwargs["check_version"] is True


def test_edge_scope_uses_exact_name_or_explicit_lcm_id(provider):
    provider.client.get.return_value = {
        "domainId": "domain-1",
        "nsxtEdgeClusters": [
            {"id": "nsx.test:edge-a", "name": "Edge A"},
            {"id": "nsx.test:edge-b", "name": "Edge B"},
        ],
    }
    assert provider.resolve_edge_cluster("domain-1", cluster_name="Edge A")["id"] == (
        "nsx.test:edge-a"
    )
    assert (
        provider.resolve_edge_cluster(
            "domain-1", cluster_id="nsx.test:edge-b", cluster_name="Edge A"
        )["id"]
        == "nsx.test:edge-b"
    )
    with pytest.raises(ERROR, match="Expected one NSX Edge cluster"):
        provider.resolve_edge_cluster("domain-1", cluster_name="Edge")


@pytest.mark.parametrize(
    "cluster_id, domain_status, edge_health, healthy, versions",
    [
        ("nsx.test:edge-a", "ACTIVE", "UP", True, ["9.1.1.0.25691514"]),
        ("nsx.test:edge-a", "ERROR", "UP", False, ["9.1.1.0.25691514"]),
        ("nsx.test:edge-a", "ACTIVE", "DOWN", False, ["9.1.1.0.25691514"]),
        (None, "ACTIVE", "UP", True, ["9.1.1.0.25691514", "9.1.1.0.25691514"]),
    ],
)
def test_edge_report_does_not_compare_the_manager_build(
    provider, cluster_id, domain_status, edge_health, healthy, versions
):
    provider.client.get.side_effect = [
        {"status": domain_status},
        {
            "domainId": "domain-1",
            "nsxtEdgeClusters": [
                {
                    "id": "nsx.test:edge-a",
                    "version": "9.1.1.0.25691514",
                    "resourceHealth": edge_health,
                },
                {"id": "nsx.test:edge-b", "version": "9.1.1.0.25691514", "resourceHealth": "UP"},
            ],
        },
    ]
    result = provider.validate_post_upgrade(
        "domain-1", "NSX_EDGE", "9.1.1.0.25691509", bundle_id="bundle-1", cluster_id=cluster_id
    )
    assert result["healthy"] is healthy
    assert result["componentVersions"] == versions
    assert result["versionChecked"] is False
    assert result["expectedVersion"] is None
    assert provider.client.get.call_args_list == [
        call("/v1/domains/domain-1"),
        call("/v1/upgradables/domains/domain-1/nsxt"),
    ]


def test_edge_applicability_ignores_other_edge_clusters(provider):
    provider.client.elements.side_effect = [[], []]
    provider.client.get.return_value = {
        "domainId": "domain-1",
        "bundleId": "bundle-1",
        "nsxtEdgeClusters": [
            {"id": "nsx.test:edge-a", "upgradeStatus": "COMPLETED"},
            {"id": "nsx.test:edge-b", "upgradeStatus": "ERROR"},
        ],
        "nsxtFinalize": {"id": "nsx.test:Finalize", "upgradeStatus": "AVAILABLE"},
    }
    decision = provider.assess_upgrade(
        "NSX_EDGE",
        "domain-1",
        {"id": "bundle-1", "downloadStatus": "SUCCESSFUL"},
        {"cluster_id": "nsx.test:edge-a"},
    )
    assert decision.status == "COMPLETED"


def test_edge_name_overrides_an_inherited_cluster_id_before_draft_submission(workflow, monkeypatch):
    orch, provider = workflow
    provider.resolve_edge_cluster = Mock(return_value={"id": "nsx.test:edge-a"})
    monkeypatch.setattr(execution, "_orch", lambda **kwargs: orch)
    monkeypatch.setattr(execution, "_u", lambda: {"options": {"cluster_id": "nsx.test:edge-b"}})
    execution.run(
        component_type="NSX_EDGE",
        target_version="9.1.0-123",
        domain_id="domain-1",
        schedule_for_later=False,
        options={"cluster_name": "Edge A"},
    )

    provider.resolve_edge_cluster.assert_called_once_with(
        "domain-1", cluster_id=None, cluster_name="Edge A"
    )
    assert provider.create_upgrade.call_args.kwargs["cluster_id"] == "nsx.test:edge-a"
    assert "cluster_name" not in provider.create_upgrade.call_args.kwargs
    assert provider.validate_post_upgrade.call_args.kwargs["cluster_id"] == "nsx.test:edge-a"


@pytest.mark.parametrize("options", [{}, {"cluster_id": None, "cluster_name": None}])
def test_edge_stages_allow_upgrade_without_a_cluster_filter(workflow, options):
    orch, provider = workflow
    provider.resolve_edge_cluster = Mock()

    _run_sequence(orch, [{"type": "NSX_EDGE", "options": options}])

    provider.resolve_edge_cluster.assert_not_called()
    assert "cluster_id" not in provider.create_upgrade.call_args.kwargs
    assert "cluster_name" not in provider.create_upgrade.call_args.kwargs


def test_resource_without_id_never_triggers_run(provider):
    provider.client.get.side_effect = [
        bundle(component="VCENTER"),
        {"vcenters": [{"fqdn": "vc.test"}]},
    ]
    provider.client.post.return_value = {
        "queryId": "q",
        "resources": [{"checkSets": []}],
    }
    with pytest.raises(ERROR, match="selected VCENTER resource"):
        provider.start_precheck("u-1", "domain-1", "bundle-1", "VCENTER")
    assert provider.client.post.call_count == 1


def test_empty_check_sets_trigger_run_without_selection(provider):
    provider.client.get.side_effect = [
        bundle(component="NSX_T_MANAGER"),
        {"nsxtCluster": {"id": "nsx-1", "vipFqdn": "nsx.test"}},
    ]
    provider.client.post.side_effect = [
        {
            "queryId": "q",
            "resources": [
                {
                    "resourceId": "nsx-1",
                    "resourceType": "NSX_T_MANAGER",
                    "resourceName": "nsx.test",
                }
            ],
        },
        {"id": "run-1"},
    ]
    assert (
        provider.start_precheck("u-1", "domain-1", "bundle-1", "NSX_T_MANAGER")["checkSetId"]
        == "run-1"
    )
    path, payload = provider.client.post.call_args.args
    assert path == "/v1/system/check-sets"
    assert "checkSets" not in payload["resources"][0]
    assert payload["resources"][0]["resourceId"] == "nsx-1"
    assert payload["contextVariables"] == {"upgradeId": "u-1"}


def test_state_dry_run_false_string_does_not_mask_live_result(monkeypatch):
    called = Mock(return_value={"changed": True, "comment": "changed", "data": {"id": "u-1"}})
    monkeypatch.setattr(states, "__opts__", {"test": False}, raising=False)
    monkeypatch.setattr(states, "__salt__", {"vcf_upgrade.run": called}, raising=False)
    assert states.upgraded("test", dry_run="false")["result"] is True
    assert called.call_args.kwargs["dry_run"] is False


def test_native_pillar_and_profile_configuration(monkeypatch):
    opts = {
        "pillar": {
            "saltext.vcf": {
                "sddc_manager": {
                    "host": "default.test",
                    "username": "u",
                    "password": "p",
                },
                "profiles": {
                    "other": {
                        "sddc_manager": {
                            "host": "other.test",
                            "username": "u2",
                            "password": "p2",
                            "port": 8443,
                        }
                    }
                },
                "vcf_upgrade": {"target_release": "9.1.0.0"},
            }
        },
        "cachedir": "/tmp/salt-cache",
    }
    monkeypatch.setattr(execution, "__opts__", opts, raising=False)
    assert execution._provider().client.base_url == "https://default.test:443"
    assert execution._provider(profile="other").client.base_url == "https://other.test:8443"
    assert execution._u()["target_release"] == "9.1.0.0"
    assert execution._orch().provider.client.base_url


def test_native_port_does_not_import_standalone_package():
    from pathlib import Path

    package = Path(api.__file__).parents[1]
    for relative in [
        "clients/vcf_upgrade.py",
        "modules/vcf_upgrade.py",
        "states/vcf_upgrade.py",
        "utils/vcf_upgrade_orchestrator.py",
        "utils/vcf_upgrade_transport.py",
    ]:
        assert "saltext.vcf_automation" not in (package / relative).read_text()


def test_nested_precheck_error_code_is_failure(provider):
    provider.client.get.return_value = {
        "validationResult": {"nestedErrors": [{"errorCode": "BLOCKER"}]}
    }
    with pytest.raises(ERROR, match="failed"):
        provider.wait_precheck("check-1", timeout=1, interval=0.01)


def test_upgrade_poll_tolerates_restart_http_failure(provider, monkeypatch):
    provider.client.get.side_effect = [
        transport.SddcHttpError("GET", "/v1/upgrades/u-1", 503),
        {"status": "COMPLETED_WITH_SUCCESS"},
    ]
    monkeypatch.setattr(api.time, "sleep", lambda seconds: None)
    assert (
        provider.wait_upgrade("u-1", timeout=1, interval=0.01)["upgradeStatus"]
        == "COMPLETED_WITH_SUCCESS"
    )


def test_upgrade_poll_does_not_hide_authorization_failure(provider):
    provider.client.get.side_effect = transport.SddcHttpError("GET", "/v1/upgrades/u-1", 403)
    with pytest.raises(transport.SddcHttpError):
        provider.wait_upgrade("u-1", timeout=1, interval=0.01)
    assert provider.client.get.call_count == 1


def test_lost_precheck_reply_uses_discovered_check_set(workflow):
    orch, provider = workflow
    provider.find_upgrade.return_value = {"id": "draft", "status": "DRAFT"}
    provider.start_precheck.side_effect = transport.SddcConnectionError("lost response")
    with pytest.raises(ERROR):
        _stage(orch, "VCENTER", "precheck")
    provider.find_precheck.return_value = "remote-check"
    provider.precheck_status = Mock(return_value={"failed": False})
    _stage(orch, "VCENTER", "precheck")
    assert provider.wait_precheck.call_args.args[0] == "remote-check"
    provider.start_precheck.assert_called_once()


def test_postcondition_failure_resumes_without_new_upgrade(workflow):
    orch, obj = workflow
    obj.validate_post_upgrade.return_value = {"healthy": False}
    with pytest.raises(ERROR, match="inventory validation"):
        _full_upgrade(orch, "SDDC_MANAGER", "9.1.0-123")
    obj.find_upgrade.return_value = {
        "id": "upgrade-1",
        "status": "COMPLETED_WITH_SUCCESS",
    }
    obj.validate_post_upgrade.return_value = {"healthy": True}
    _full_upgrade(orch, "SDDC_MANAGER", "9.1.0-123")
    obj.create_upgrade.assert_called_once()


def test_duplicate_component_names_fail_before_submission(workflow):
    orch, obj = workflow
    with pytest.raises(ERROR, match="unique"):
        _run_sequence(orch, ["VCENTER", "VCENTER"], "9.1.0-123")
    obj.create_upgrade.assert_not_called()


def test_invalid_sequence_option_rejected_before_any_submission(workflow):
    orch, obj = workflow
    with pytest.raises(ERROR, match="Unsupported upgrade options"):
        _run_sequence(
            orch,
            [
                "SDDC_MANAGER",
                {"type": "VCENTER", "options": {"misspelled_option": True}},
            ],
            "9.1.0-123",
        )
    obj.create_upgrade.assert_not_called()


def test_profile_typo_rejected_before_connecting():
    with pytest.raises(ERROR, match="Unknown SDDC Manager profile"):
        api.get_provider(
            {
                "pillar": {
                    "saltext.vcf": {
                        "sddc_manager": {
                            "host": "default.test",
                            "username": "u",
                            "password": "p",
                        }
                    }
                }
            },
            profile="typo",
        )


def test_completed_dry_run_is_unchanged_and_does_not_write(workflow):
    orch, obj = workflow
    _full_upgrade(orch, "SDDC_MANAGER", "9.1.0-123")
    obj.find_upgrade.return_value = {
        "id": "upgrade-1",
        "status": "COMPLETED_WITH_SUCCESS",
    }
    assert not _full_upgrade(orch, "SDDC_MANAGER", "9.1.0-123", dry_run=True)["changed"]
    obj.create_upgrade.assert_called_once()


# ---------------------------------------------------------------------------
# depot sync
# ---------------------------------------------------------------------------


def test_sync_depot_triggers_then_waits_for_completion(provider, monkeypatch):
    monkeypatch.setattr(api.time, "sleep", lambda seconds: None)
    provider.client.get.side_effect = [
        {"syncStatus": "SYNC_COMPLETED"},  # idle before
        {"syncStatus": "SYNC_IN_PROGRESS"},
        {"syncStatus": "SYNC_COMPLETED", "lastSyncCompletionTimestamp": "t"},
    ]
    provider.client.patch.return_value = {"syncStatus": "SYNC_IN_PROGRESS"}
    info = provider.sync_depot(timeout=60, interval=1)
    assert info["syncStatus"] == "SYNC_COMPLETED"
    provider.client.patch.assert_called_once()
    assert provider.client.patch.call_args.args[0] == api.DEPOT_SYNC_PATH


def test_sync_depot_waits_on_a_running_sync_without_starting_another(provider, monkeypatch):
    monkeypatch.setattr(api.time, "sleep", lambda seconds: None)
    provider.client.get.side_effect = [
        {"syncStatus": "SYNC_IN_PROGRESS"},
        {"syncStatus": "SYNC_COMPLETED"},
    ]
    provider.sync_depot(timeout=60, interval=1)
    provider.client.patch.assert_not_called()


def test_sync_depot_failure_reports_the_error_message(provider, monkeypatch):
    monkeypatch.setattr(api.time, "sleep", lambda seconds: None)
    provider.client.patch.return_value = {"syncStatus": "SYNC_IN_PROGRESS"}
    provider.client.get.side_effect = [
        {"syncStatus": "SYNC_FAILED", "errorMessage": "old failure"},
        {
            "syncStatus": "SYNC_FAILED",
            "errorMessage": "Vmware compatibility data download failed.",
        },
    ]
    with pytest.raises(ERROR, match="compatibility data download failed"):
        provider.sync_depot(timeout=60, interval=1)


def test_sync_depot_times_out(provider, monkeypatch):
    clock = iter([0, 0, 0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100])
    monkeypatch.setattr(api.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(api.time, "sleep", lambda seconds: None)
    provider.client.get.return_value = {"syncStatus": "SYNC_IN_PROGRESS"}
    with pytest.raises(ERROR, match="Timed out"):
        provider.sync_depot(timeout=5, interval=1)


@pytest.mark.parametrize("stage", ["validate", "all"])
def test_sequence_syncs_depot_before_bundle_lookup(workflow, stage):
    orch, obj = workflow
    order = Mock()
    obj.sync_depot = order.sync
    obj.find_bundle = order.find
    order.find.return_value = bundle()
    _run_sequence(orch, ["SDDC_MANAGER"], "9.1.0-123", stage=stage, sync_depot=True)
    names = [call[0] for call in order.mock_calls]
    assert names.index("sync") < names.index("find")


def test_exact_target_published_by_depot_sync_is_found(workflow):
    orch, provider = workflow
    provider.find_bundle.return_value = None

    def refresh(*args):
        provider.find_bundle.return_value = bundle()

    provider.sync_depot = Mock(side_effect=refresh)
    result = _run_sequence(orch, ["SDDC_MANAGER"], "9.1.0-123", sync_depot=True)
    assert result["data"]["sequence"][0]["bundleId"] == "bundle-1"
    provider.sync_depot.assert_called_once()


def test_sequence_does_not_sync_in_dry_run_or_when_disabled(workflow):
    orch, obj = workflow
    obj.sync_depot = Mock()
    _run_sequence(orch, ["SDDC_MANAGER"], "9.1.0-123", dry_run=True, sync_depot=True)
    _run_sequence(orch, ["SDDC_MANAGER"], "9.1.0-123", sync_depot=False)
    obj.sync_depot.assert_not_called()


@pytest.mark.parametrize(
    "depot, expected",
    [
        ({"type": "online"}, True),
        ({"type": "online", "sync": False}, False),
        ({"type": "online", "sync": "false"}, False),
        ({"type": "offline"}, False),
        ({}, False),
        (None, False),
    ],
)
def test_depot_sync_enabled_only_for_online_depots(depot, expected):
    assert execution._sync_depot_enabled({"depot": depot}) is expected


@pytest.mark.parametrize("image_type", ["PATCH", "FUTURE_TYPE"])
def test_bundle_lookup_matches_image_type_on_requested_component(provider, image_type):
    selected = bundle(component="VCENTER", bid="selected")
    selected["components"][0]["imageType"] = image_type
    install = bundle(component="VCENTER", bid="install")
    install["components"][0]["imageType"] = "INSTALL"
    install["components"].append({"type": "HOST", "imageType": image_type})
    untyped = bundle(component="VCENTER", bid="untyped")
    del untyped["components"][0]["imageType"]
    provider.client.elements.return_value = [untyped, install, selected]
    assert provider.find_bundle("VCENTER", "9.1.0-123", image_type=image_type) == selected
    assert (
        provider.ensure_bundle_download("VCENTER", "9.1.0-123", image_type=image_type)["bundleId"]
        == "selected"
    )
    provider.client.elements.return_value = [untyped, install]
    assert provider.list_bundle_builds("9.1.0", "VCENTER", image_type) == []


@pytest.mark.parametrize("via_task", [False, True])
@pytest.mark.parametrize("component", ["VCENTER", "HOST"])
def test_cancelled_upgrade_is_not_recovered(provider, via_task, component):
    task = {
        "id": "task",
        "resources": [
            {"type": "BUNDLE", "resourceId": "bundle-1"},
            {"type": "UPGRADE_ID", "resourceId": "cancelled"},
        ],
    }
    provider.client.elements.side_effect = [
        [] if via_task else [{"id": "cancelled", "bundleId": "bundle-1"}],
        [task] if via_task else [],
    ]
    # The cancelled upgrade has no resource details. Its options can differ.
    provider.client.get.return_value = {
        "id": "cancelled",
        "bundleId": "bundle-1",
        "status": "CANCELLED",
    }
    options = {"cluster_id": "cluster"} if component == "HOST" else {}
    assert provider.find_upgrade("domain", "bundle-1", component, options) is None


@pytest.mark.parametrize("status", ["DRAFT", "INPROGRESS", "CANCELLING", "COMPLETED_WITH_SUCCESS"])
def test_cancelled_history_does_not_hide_current_upgrade(provider, status):
    provider.client.elements.side_effect = [[{"id": "old"}, {"id": "current"}], []]
    details = {
        "old": {"id": "old", "bundleId": "bundle-1", "status": "CANCELLED"},
        "current": {
            "id": "current",
            "bundleId": "bundle-1",
            "status": status,
            "resourceType": "CLUSTER",
            "resourceUpgradeSpecs": [
                {"resourceId": "cluster", "personalitySpec": {"personalityId": "image"}}
            ],
        },
    }
    provider.upgrade_status = Mock(side_effect=lambda uid: details[uid])
    options = {"cluster_id": "cluster", "personality_id": "image"}
    assert provider.find_upgrade("domain", "bundle-1", "HOST", options) == details["current"]


def test_cancelled_upgrade_during_polling_still_fails(provider):
    provider.upgrade_status = Mock(return_value={"status": "CANCELLED"})
    with pytest.raises(ERROR, match="ended with CANCELLED"):
        provider.wait_upgrade("upgrade", timeout=30, interval=1)


def _failed_upgrade(provider, task, component="VCENTER", uid="failed"):
    resource = "cluster" if component == "HOST" else "domain"
    provider.client.elements.side_effect = [[{"id": uid}], []]
    provider.upgrade_status = Mock(
        return_value={
            "id": uid,
            "bundleId": "bundle-1",
            "status": "COMPLETED_WITH_FAILURE",
            "resourceType": "CLUSTER" if component == "HOST" else "DOMAIN",
            "resourceUpgradeSpecs": [{"resourceId": resource}],
        }
    )
    provider.client.get.return_value = task
    options = {"cluster_id": "cluster"} if component == "HOST" else {}
    return api.VcfUpgradeProvider.find_upgrade(provider, "domain", "bundle-1", component, options)


@pytest.mark.parametrize("component", ["VCENTER", "HOST"])
def test_nonretryable_failed_upgrade_is_history(provider, component):
    task = {"id": "failed", "status": "FAILED", "isRetryable": False}
    assert _failed_upgrade(provider, task, component) is None
    provider.client.get.assert_called_once_with("/v1/tasks/failed")


@pytest.mark.parametrize(
    "task",
    [
        {"id": "failed", "status": "IN_PROGRESS", "isRetryable": False},
        {"id": "failed", "status": "FAILED"},
        {"id": "other", "status": "FAILED", "isRetryable": False},
    ],
)
def test_failed_upgrade_with_uncertain_task_blocks_replacement(provider, task):
    with pytest.raises(ERROR, match="Cannot determine retryability"):
        _failed_upgrade(provider, task)


def test_retryable_failure_remains_recoverable(provider):
    task = {"id": "failed", "status": "FAILED", "isRetryable": True}
    assert _failed_upgrade(provider, task)["id"] == "failed"


def _retryable_failure(provider):
    """Detect the failed upgrade with the real provider, as SDDC Manager reports it."""
    task = {"id": "old", "status": "FAILED", "isRetryable": True}
    record = _failed_upgrade(provider, task, uid="old")
    provider.client.elements.side_effect = None
    provider.client.get.return_value = {}
    return record


def test_retryable_failed_upgrade_is_prechecked_and_retried(workflow):
    orch, provider = workflow
    provider.find_upgrade.return_value = _retryable_failure(provider)
    result = _stage(orch, "VCENTER", "precheck")
    assert result["data"]["sequence"][0]["status"] == "PRECHECK_COMPLETED"
    provider.client.patch.assert_not_called()
    provider.find_precheck.return_value = "run-1"
    provider.precheck_status = Mock(return_value={"status": "COMPLETED", "failed": False})
    result = _stage(orch, "VCENTER", "upgrade")
    assert result["data"]["sequence"][0]["status"] == "UPGRADE_COMPLETED"
    provider.client.patch.assert_called_once_with("/v1/tasks/old", {})
    provider.create_upgrade.assert_not_called()


@pytest.mark.parametrize("stage", ["upgrade", "all"])
def test_retryable_failure_is_not_retried_against_an_approved_schedule(workflow, stage):
    orch, provider = workflow
    provider.find_upgrade.return_value = _retryable_failure(provider)
    spec = {
        "type": "VCENTER",
        "target_version": "9.1.0-123",
        "schedule_for_later": True,
        "scheduled_timestamp": "2999-01-01T00:00:00Z",
    }
    with pytest.raises(ERROR, match="can only be retried now"):
        orch.sequence([spec], stage=stage, domain_id="domain-1")
    provider.client.patch.assert_not_called()
    provider.start_precheck.assert_not_called()


def test_lost_retry_reply_resumes_the_running_upgrade(workflow):
    orch, provider = workflow
    provider.find_upgrade.return_value = _retryable_failure(provider)
    provider.client.patch.side_effect = transport.SddcConnectionError("lost reply")
    provider.upgrade_status = Mock(return_value={"status": "IN_PROGRESS"})
    result = _stage(orch, "VCENTER", "upgrade")
    assert result["data"]["sequence"][0]["status"] == "UPGRADE_COMPLETED"
    provider.client.patch.assert_called_once_with("/v1/tasks/old", {})
    provider.create_upgrade.assert_not_called()


def test_unknown_retry_result_does_not_create_another_upgrade(workflow):
    orch, provider = workflow
    provider.find_upgrade.return_value = _retryable_failure(provider)
    provider.client.patch.side_effect = transport.SddcConnectionError("lost reply")
    provider.upgrade_status = Mock(return_value={"status": "COMPLETED_WITH_FAILURE"})
    with pytest.raises(ERROR, match="Retry outcome unknown"):
        _stage(orch, "VCENTER", "upgrade")
    provider.client.patch.assert_called_once()
    provider.create_upgrade.assert_not_called()


def test_retryable_failure_does_not_retry_when_precheck_fails(workflow):
    orch, provider = workflow
    provider.find_upgrade.return_value = _retryable_failure(provider)
    provider.wait_precheck.return_value = {"failed": True, "issues": []}
    with pytest.raises(ERROR, match="Precheck failed"):
        _stage(orch, "VCENTER", "upgrade")
    provider.client.patch.assert_not_called()
    provider.create_upgrade.assert_not_called()


@pytest.mark.parametrize("old_status", ["CANCELLED", "COMPLETED_WITH_FAILURE"])
def test_terminal_host_is_replaced_with_new_draft_and_prechecked(workflow, old_status):
    orch, provider = workflow
    provider.find_upgrade = api.VcfUpgradeProvider.find_upgrade.__get__(provider)
    records = {
        "old": {
            "id": "old",
            "bundleId": "bundle-1",
            "status": old_status,
            "resourceType": "CLUSTER",
            "resourceUpgradeSpecs": [{"resourceId": "cluster"}],
        }
    }
    provider.client.get.return_value = {"id": "old", "status": "FAILED", "isRetryable": False}
    provider.client.elements.side_effect = lambda path, *args: (
        [{"id": uid} for uid in records] if path == "/v1/upgrades" else []
    )
    provider.upgrade_status = Mock(side_effect=lambda uid: records[uid])

    def create(**kwargs):
        records["new"] = {
            "id": "new",
            "bundleId": "bundle-1",
            "status": "DRAFT",
            "resourceType": "CLUSTER",
            "resourceUpgradeSpecs": [
                {"resourceId": "cluster", "personalitySpec": {"personalityId": "image"}}
            ],
        }
        return {"upgradeId": "new", "draftModeUsed": True}

    provider.create_upgrade.side_effect = create
    component = {"type": "HOST", "options": {"cluster_id": "cluster", "personality_id": "image"}}
    _run_sequence(orch, [component], stage="validate")
    provider.create_upgrade.assert_not_called()
    _run_sequence(orch, [component], stage="precheck")
    provider.create_upgrade.assert_called_once()
    provider.start_precheck.assert_called_once_with(
        "new", "domain-1", "bundle-1", "HOST", resource_id=None
    )
    provider.execute_upgrade.assert_not_called()


def test_recover_upgrade_via_bundle_task_and_check_nsx_phase(provider):
    task = {
        "id": "task-1",
        "resources": [
            {"type": "BUNDLE", "resourceId": "bundle-1"},
            {"type": "UPGRADE_ID", "resourceId": "upgrade-1"},
        ],
    }
    provider.client.elements.side_effect = [[], [task], [], [task]]
    detail = completed_edge_upgrade()
    detail["id"] = "upgrade-1"
    detail["status"] = "INPROGRESS"
    detail["nsxtUpgradeUserInputSpec"]["nsxtUpgradeOptions"]["isEdgeOnlyUpgrade"] = False
    provider.client.get.return_value = detail
    assert provider.find_upgrade("domain-1", "bundle-1", "NSX_EDGE", {}) == detail
    assert provider.find_upgrade("domain-1", "bundle-1", "NSX_T_MANAGER", {}) is None
    provider.client.post.assert_not_called()


def test_missing_nsx_phase_blocks_submission(provider):
    detail = completed_edge_upgrade()
    del detail["nsxtUpgradeUserInputSpec"]
    provider.client.elements.side_effect = [[detail], []]
    provider.client.get.return_value = detail
    with pytest.raises(ERROR, match="confirm NSX phase"):
        provider.find_upgrade("domain-1", "bundle-1", "NSX_T_MANAGER", {})


def test_find_precheck_correlates_upgrade_resource_and_target(provider):
    target = "9.1.0.0-456"
    resource = {"type": "VCENTER", "domainId": "d", "targetVersion": target}
    row = {
        "id": "right",
        "timestamp": 2,
        "domainInputs": [{"domainId": "d"}],
        "metadata": {
            "upgradeId": "u",
            "targetVersion": target,
            "resources": [resource],
        },
    }
    rows = [
        row,
        dict(row, id="older", timestamp=1),
        dict(
            row,
            id="other-upgrade",
            timestamp=3,
            metadata=dict(row["metadata"], upgradeId="another"),
        ),
        dict(
            row,
            id="other-domain",
            timestamp=4,
            metadata=dict(row["metadata"], resources=[dict(resource, domainId="elsewhere")]),
        ),
    ]
    provider.client.get.side_effect = [bundle(component="VCENTER"), rows]
    assert provider.find_precheck("u", "d", "b", "VCENTER") == "right"
    provider.client.get.assert_called_with("/v1/system/check-sets", params={"domainId": "d"})


def test_personality_recovery_waits_for_accepted_import(provider):
    task = {
        "id": "t",
        "type": "PERSONALITY_UPLOAD",
        "status": "IN_PROGRESS",
        "name": "vSphere Lifecycle Manager Image Upload esx-123",
    }
    provider.client.elements.side_effect = [
        [task],
        [{"personalityId": "p", "personalityName": "esx-123"}],
    ]
    assert provider.import_host_personality("esx-123", "v", "c") == "p"
    provider.client.wait_task.assert_called_once()
    provider.client.post.assert_not_called()


def test_host_reuses_committed_image_after_interruption(provider, monkeypatch):
    monkeypatch.setattr(execution, "__opts__", {}, raising=False)
    monkeypatch.setattr(
        execution.esxi_vlcm,
        "base_image_get",
        Mock(return_value={"version": "9.1.0-0.0.123"}),
    )
    create = Mock()
    monkeypatch.setattr(execution.cluster_config_software, "draft_create", create)
    provider.import_host_personality = Mock(return_value="p")
    assert (
        execution._create_host_image(provider, None, "c", "mor", "v", "image", "9.1.0-0.0.123")
        == "p"
    )
    create.assert_not_called()


def _host_payload(provider, **options):
    provider.client.get.return_value = {"domain": {"id": "domain"}}
    return provider.build_upgrade_payload(
        "domain",
        "bundle",
        "9.0.0-24755229",
        "HOST",
        cluster_id="cluster",
        personality_id="personality",
        **options,
    )


def _host_draft():
    return {
        "id": "upgrade",
        "parallelUpgrade": True,
        "resourceUpgradeSpecs": [
            {
                "resourceId": "cluster",
                "personalitySpec": {"personalityId": "personality"},
                "esxUpgradeOptionsSpec": {
                    "disableDpm": True,
                    "disableHac": False,
                    "enableQuickboot": True,
                    "enableQuickPatch": True,
                    "evacuateOfflineVms": True,
                    "enforceHclValidation": False,
                    "esxUpgradeFailureAction": {
                        "action": "RETRY",
                        "retryCount": 3,
                        "retryDelay": 300,
                    },
                    "preRemediationPowerAction": "DO_NOT_CHANGE_VMS_POWER_STATE",
                },
            }
        ],
    }


@pytest.mark.parametrize("version", [(9, 0), (9, 1)])
def test_recovered_host_draft_matches_supported_defaults(provider, version):
    provider.manager_version.return_value = version
    requested = _host_payload(provider)
    options = requested["resourceUpgradeSpecs"][0]["esxUpgradeOptionsSpec"]
    assert options["enforceHclValidation"] is False
    assert "silenceVsanHclDuringUpgrade" not in options
    assert "quickPatchOptions" not in options
    provider.validate_recovered_options(_host_draft(), requested)


def test_recovered_host_draft_must_show_requested_hcl_and_quick_patch(provider):
    requested = _host_payload(
        provider, esx_enforce_hcl_validation=True, esx_quick_patch_mode="ENFORCE"
    )
    draft = _host_draft()
    options = draft["resourceUpgradeSpecs"][0]["esxUpgradeOptionsSpec"]
    with pytest.raises(ERROR, match="enforceHclValidation"):
        provider.validate_recovered_options(draft, requested)
    options["enforceHclValidation"] = True
    with pytest.raises(ERROR, match="quickPatchOptions"):
        provider.validate_recovered_options(draft, requested)
    options["quickPatchOptions"] = {"quickPatchMode": "ENFORCE"}
    provider.validate_recovered_options(draft, requested)


def test_90_keeps_host_hcl_enforcement_configurable(provider):
    provider.manager_version.return_value = (9, 0)
    requested = _host_payload(provider, esx_enforce_hcl_validation=True)

    options = requested["resourceUpgradeSpecs"][0]["esxUpgradeOptionsSpec"]
    assert options["enforceHclValidation"] is True
    assert "silenceVsanHclDuringUpgrade" not in options


@pytest.mark.parametrize("silence", [True, False])
def test_90_rejects_explicit_vsan_hcl_alarm_silencing(provider, silence):
    provider.manager_version.return_value = (9, 0)
    with pytest.raises(ERROR, match="unsupported by SDDC Manager 9.0"):
        _host_payload(provider, esx_silence_vsan_hcl_during_upgrade=silence)


@pytest.mark.parametrize("silence", [True, False])
def test_91_host_payload_and_recovery_respect_explicit_vsan_alarm_silencing(provider, silence):
    provider.manager_version.return_value = (9, 1)
    requested = _host_payload(provider, esx_silence_vsan_hcl_during_upgrade=silence)
    options = requested["resourceUpgradeSpecs"][0]["esxUpgradeOptionsSpec"]
    assert options["silenceVsanHclDuringUpgrade"] is silence
    assert options["enforceHclValidation"] is False

    draft = _host_draft()
    draft_options = draft["resourceUpgradeSpecs"][0]["esxUpgradeOptionsSpec"]
    with pytest.raises(ERROR, match="silenceVsanHclDuringUpgrade"):
        provider.validate_recovered_options(draft, requested)
    draft_options["silenceVsanHclDuringUpgrade"] = not silence
    with pytest.raises(ERROR, match="silenceVsanHclDuringUpgrade"):
        provider.validate_recovered_options(draft, requested)
    draft_options["silenceVsanHclDuringUpgrade"] = silence
    provider.validate_recovered_options(draft, requested)


def test_recovered_vcenter_draft_requires_requested_network(provider):
    payload = provider.build_upgrade_payload(
        "d",
        "b",
        "9.1.0-123",
        "VCENTER",
        vcenter_network_mode="STATIC",
        vcenter_temporary_ip="10.1.2.3",
        vcenter_temporary_gateway="10.1.2.1",
        vcenter_temporary_subnet_mask="255.255.255.0",
    )
    spec = dict(payload["vcenterUpgradeUserInputSpecs"][0])
    detail = {"id": "u", "vcenterUpgradeUserInputSpec": spec}
    provider.validate_recovered_options(detail, payload)
    del spec["temporaryNetwork"]
    with pytest.raises(ERROR, match="temporaryNetwork"):
        provider.validate_recovered_options(detail, payload)


def test_recovered_nsx_draft_requires_requested_parallel_options(provider):
    provider.client.get.return_value = {"nsxtCluster": {"vipFqdn": "nsx.test"}}
    payload = provider.build_upgrade_payload(
        "d", "b", "9.1.0-123", "NSX_T_MANAGER", nsx_host_clusters_upgrade_parallel=True
    )
    detail = {
        "id": "u",
        "nsxtUpgradeUserInputSpec": deepcopy(payload["nsxtUpgradeUserInputSpecs"][0]),
    }
    detail["nsxtUpgradeUserInputSpec"]["nsxtUpgradeOptions"][
        "isHostClustersUpgradeParallel"
    ] = False
    with pytest.raises(ERROR, match="isHostClustersUpgradeParallel"):
        provider.validate_recovered_options(detail, payload)


def test_rechecks_remote_after_precheck_and_before_create(workflow):
    orch, provider = workflow
    provider.find_upgrade.side_effect = [
        None,
        {"id": "other-worker", "status": "INPROGRESS"},
    ]
    result = _stage(orch, "SDDC_MANAGER", "upgrade")
    assert result["data"]["sequence"][0]["upgradeId"] == "other-worker"
    provider.create_upgrade.assert_not_called()


def test_single_component_requires_explicit_selection(workflow, monkeypatch):
    orch, provider = workflow
    monkeypatch.setattr(execution, "_orch", lambda **kwargs: orch)
    monkeypatch.setattr(execution, "_u", lambda: {})
    with pytest.raises(ERROR, match="explicit component_type"):
        execution.run()
    provider.create_upgrade.assert_not_called()


@pytest.mark.parametrize("component", ["VCENTER", "SDDC_MANAGER"])
def test_ambiguous_domain_precheck_resource_rejected(provider, component):
    appliances = [{"fqdn": name, "domain": {"id": "domain"}} for name in ("one", "two")]
    provider.client.get.return_value = {"id": "domain", "vcenters": appliances}
    provider.client.elements.return_value = appliances
    with pytest.raises(ERROR, match=f"Expected one {component} resource"):
        provider.resolve_upgrade_resource("domain", component)
    provider.client.post.assert_not_called()


def test_manager_lock_blocks_second_worker_before_discovery(workflow, tmp_path):
    orch, provider = workflow
    other = orchestration.VcfUpgradeOrchestrator(provider, cachedir=tmp_path)
    with orch.manager_lock():
        with pytest.raises(ERROR, match="Another VCF upgrade"):
            _run_sequence(other, ["SDDC_MANAGER"], "9.1.0-123")
        provider.find_bundle.assert_not_called()
        provider.create_upgrade.assert_not_called()
    assert _run_sequence(other, ["SDDC_MANAGER"], "9.1.0-123")["changed"]


def test_host_cluster_lock_covers_discovery(workflow, monkeypatch):
    orch, provider = workflow
    monkeypatch.setattr(execution, "_orch", lambda **kwargs: orch)
    monkeypatch.setattr(execution, "_u", lambda: {})
    with orch.manager_lock():
        with pytest.raises(ERROR, match="Another VCF upgrade"):
            execution.run_host_clusters(domain_id="domain-1")
    provider.client.elements.assert_not_called()


@pytest.mark.parametrize(
    "entries,domain,match",
    [
        (
            [{"type": "SDDC_MANAGER", "target_version": "9.1.0"}],
            "d",
            "exact target build",
        ),
        (
            [{"type": "SDDC_MANAGER", "skip_inapplicable": True, "schedule_for_later": False}],
            "d",
            "exact target build",
        ),
        ([{"type": "SDDC_MANAGER", "target_version": "9.1.0-123"}], None, "domain_id"),
        (
            [{"type": "SDDC_MANAGER", "target_version": "9.1.0-123"}],
            "d",
            "approve execution",
        ),
        (
            [
                {
                    "type": "SDDC_MANAGER",
                    "target_version": "9.1.0-123",
                    "schedule_for_later": False,
                },
                {
                    "type": "VCENTER",
                    "target_version": "9.1.0-123",
                    "schedule_for_later": True,
                },
            ],
            "d",
            "timestamp",
        ),
        (
            [
                {
                    "type": "SDDC_MANAGER",
                    "target_version": "9.1.0-123",
                    "schedule_for_later": False,
                },
                {"type": "VCENTER", "target_version": "", "schedule_for_later": False},
            ],
            "d",
            "exact target build",
        ),
    ],
)
def test_incomplete_upgrade_sequence_does_not_write(workflow, entries, domain, match):
    orch, provider = workflow
    provider.sync_depot = Mock()
    with pytest.raises(ERROR, match=match):
        orch.sequence(entries, domain_id=domain, sync_depot=True)
    provider.sync_depot.assert_not_called()
    provider.find_bundle.assert_not_called()
    provider.start_precheck.assert_not_called()
    provider.create_upgrade.assert_not_called()
    provider.execute_upgrade.assert_not_called()
    provider.client.patch.assert_not_called()


@pytest.mark.parametrize(
    "component,domain,manager,match",
    [
        ("SDDC_MANAGER", {"id": "elsewhere"}, [], "Cannot verify selected domain"),
        (
            "SDDC_MANAGER",
            {"id": "domain-1"},
            [{"domain": {"id": "domain-1"}, "fqdn": "other.test"}],
            "Connected SDDC Manager does not match",
        ),
        ("VCENTER", {"id": "domain-1", "vcenters": []}, [], "Expected one VCENTER"),
        (
            "NSX_T_MANAGER",
            {"id": "domain-1", "nsxtCluster": {"id": "nsx-1"}},
            [],
            "vipFqdn",
        ),
    ],
)
def test_plan_requires_verified_resource(provider, component, domain, manager, match):
    provider.client.get.return_value = domain
    provider.client.elements.return_value = manager
    with pytest.raises(ERROR, match=match):
        provider.plan(component, "9.1.0-123", "domain-1", image_type="PATCH")
    provider.client.post.assert_not_called()
    provider.client.patch.assert_not_called()


def test_past_scheduled_upgrade_can_resume_but_cannot_submit(workflow):
    orch, provider = workflow
    entry = {
        "type": "SDDC_MANAGER",
        "target_version": "9.1.0-123",
        "schedule_for_later": True,
        "scheduled_timestamp": "2000-01-01T00:00:00Z",
    }
    with pytest.raises(ERROR, match="future"):
        orch.sequence([entry], domain_id="domain-1")
    provider.find_upgrade.return_value = {"id": "upgrade-1", "status": "SCHEDULED"}
    result = orch.sequence([entry], domain_id="domain-1")
    assert not result["changed"]
    provider.create_upgrade.assert_not_called()
    provider.execute_upgrade.assert_not_called()


@pytest.mark.parametrize("stage", ["precheck", "validate"])
def test_nonexecuting_stages_allow_omitted_timing(workflow, stage):
    orch, provider = workflow
    orch.sequence(
        [{"type": "SDDC_MANAGER", "target_version": "9.1.0-123"}],
        domain_id="domain-1",
        stage=stage,
    )
    provider.create_upgrade.assert_not_called()
    provider.execute_upgrade.assert_not_called()


@pytest.mark.parametrize(
    "ctype,stage,create_only",
    [
        ("SDDC_MANAGER", "all", False),
        ("SDDC_MANAGER", "upgrade", False),
        ("SDDC_MANAGER", "all", True),
        ("NSX_T_MANAGER", "all", False),
        ("NSX_T_MANAGER", "upgrade", False),
    ],
)
def test_executing_stages_require_timing_approval(workflow, ctype, stage, create_only):
    orch, provider = workflow
    with pytest.raises(ERROR, match="schedule_for_later explicitly"):
        orch.sequence(
            [{"type": ctype, "target_version": "9.1.0-123"}],
            domain_id="domain-1",
            stage=stage,
            create_only=create_only,
        )
    provider.create_upgrade.assert_not_called()
    provider.execute_upgrade.assert_not_called()


def test_execute_stage_requires_timing_approval(workflow):
    orch, provider = workflow
    provider.find_upgrade.return_value = {"id": "upgrade-1", "status": "DRAFT"}
    with pytest.raises(ERROR, match="schedule_for_later explicitly"):
        orch.sequence(
            [{"type": "NSX_T_MANAGER", "target_version": "9.1.0-123"}],
            domain_id="domain-1",
            stage="execute",
            expected_upgrade_id="upgrade-1",
        )
    provider.execute_upgrade.assert_not_called()


def test_draft_creation_alone_needs_no_timing_approval(workflow):
    orch, provider = workflow
    provider.create_upgrade.return_value["draftModeUsed"] = True
    orch.sequence(
        [{"type": "NSX_T_MANAGER", "target_version": "9.1.0-123"}],
        domain_id="domain-1",
        create_only=True,
    )
    provider.create_upgrade.assert_called_once()
    provider.execute_upgrade.assert_not_called()


def _standalone_execute(orch, monkeypatch, dry_run=False):
    monkeypatch.setattr(execution, "_orch", lambda **kwargs: orch)
    monkeypatch.setattr(execution, "_u", lambda: {})
    return execution.execute_upgrade(
        "requested",
        False,
        dry_run=dry_run,
        component_type="VCENTER",
        target_version="9.1.0-123",
        domain_id="domain-1",
    )


def test_standalone_execute_prechecks_the_requested_draft_first(workflow, monkeypatch):
    orch, provider = workflow
    provider.find_upgrade.return_value = {"id": "requested", "status": "DRAFT"}
    _standalone_execute(orch, monkeypatch)
    provider.start_precheck.assert_called_once_with(
        "requested", "domain-1", "bundle-1", "VCENTER", resource_id="resource-1"
    )
    provider.execute_upgrade.assert_called_once_with("requested", False, None)
    provider.create_upgrade.assert_not_called()


@pytest.mark.parametrize(
    "remote_id,status,precheck_failed,dry_run,error",
    [
        ("requested", "DRAFT", False, True, None),
        ("requested", "SCHEDULED", False, False, None),
        ("requested", "DRAFT", True, False, "Precheck failed"),
        ("other", "DRAFT", False, False, "upgrade_id does not match"),
    ],
)
def test_standalone_execute_does_not_execute_unless_draft_is_verified(
    workflow, monkeypatch, remote_id, status, precheck_failed, dry_run, error
):
    orch, provider = workflow
    provider.find_upgrade.return_value = {"id": remote_id, "status": status}
    provider.wait_precheck.return_value = {"failed": precheck_failed}
    with pytest.raises(ERROR, match=error) if error else nullcontext():
        _standalone_execute(orch, monkeypatch, dry_run)
    provider.execute_upgrade.assert_not_called()
    provider.create_upgrade.assert_not_called()


def _render_component_sls(config, entries):
    root = Path(__file__).resolve().parents[3] / "vcf-infra" / "vcf-upgrade"
    environment = jinja2.Environment(
        loader=jinja2.DictLoader(
            {
                "vcf-upgrade/map.jinja": "{% set cfg = config %}{% set by_type = entries %}",
                "vcf-upgrade/component.jinja": (root / "component.jinja").read_text(),
                "vcf-upgrade/vcenter.sls": (root / "vcenter.sls").read_text(),
                "vcf-upgrade/domain-release.sls": (root / "domain-release.sls").read_text(),
            }
        )
    )
    rendered = environment.get_template("vcf-upgrade/vcenter.sls").render(
        config={"target_release": "9.1.0.0", "profile": None, **config},
        entries=entries,
        opts={"id": "test-minion"},
        salt={"saltutil.running": lambda: []},
    )
    return yaml.safe_load(rendered)


@pytest.mark.parametrize("target", ["9.1.0-123", "latest"])
def test_component_sls_preserves_explicit_target_and_immediate_execution(target):
    low = _render_component_sls(
        {"domain_id": "domain-1"},
        {"VCENTER": [{"target_version": target, "schedule_for_later": False}]},
    )
    validation = low["vcf-upgrade-vcenter-validate"]["vcf_upgrade.component_validated"]
    upgrade = low["vcf-upgrade-vcenter-upgrade"]["vcf_upgrade.component_upgraded"]
    assert {"require_execution_approval": True} in validation
    assert any(arg.get("schedule_for_later") is False for arg in upgrade)
    assert {"target_version": target} in upgrade
    progress = low["notify-vcf-upgrade-vcenter-validate"]["event.send"]
    details = next(item["data"]["details"] for item in progress if "data" in item)
    assert details == f"Domain: domain-1 | Target: {target}"


@pytest.mark.parametrize(
    "pillar,domain_id,domain_name",
    [
        ({"domain_id": "domain-1"}, "domain-1", None),
        ({"domain_name": "workload"}, None, "workload"),
        ({"domain_id": "domain-2", "domain_name": "ignored"}, "domain-2", "ignored"),
    ],
)
def test_component_sls_passes_the_shared_domain_selector(pillar, domain_id, domain_name):
    low = _render_component_sls(pillar, {"VCENTER": [{"target_version": "9.1.0-123"}]})
    for state in ("vcf-upgrade-vcenter-validate", "vcf-upgrade-vcenter-upgrade"):
        arguments = next(iter(low[state].values()))
        assert {"domain_id": domain_id} in arguments
        assert {"domain_name": domain_name} in arguments


def _formula_environment(upgrade):
    root = Path(__file__).resolve().parents[3] / "vcf-infra" / "vcf-upgrade"
    defaults = yaml.safe_load((root / "defaults.yaml").read_text())
    # Supply import_yaml's parsed defaults while exercising the actual map logic.
    source = (
        (root / "map.jinja")
        .read_text()
        .replace(
            '{% import_yaml "vcf-upgrade/defaults.yaml" as defaults %}',
            "{% set defaults = formula_defaults %}",
        )
    )
    environment = jinja2.Environment(
        extensions=["jinja2.ext.do"],
        loader=jinja2.DictLoader(
            {
                "vcf-upgrade/map.jinja": source,
                "vcf-upgrade/component.jinja": (root / "component.jinja").read_text(),
                "vcf-upgrade/vcenter.sls": (root / "vcenter.sls").read_text(),
                "vcf-upgrade/domain-release.sls": (root / "domain-release.sls").read_text(),
            }
        ),
    )

    def pillar_get(key, default=None, merge=False):
        if key == "saltext.vcf":
            return {"vcf_upgrade": upgrade}
        assert key == "saltext.vcf:vcf_upgrade"
        return {**(default or {}), **upgrade}

    return environment, {
        "formula_defaults": defaults,
        "salt": {
            "pillar.get": pillar_get,
            "saltutil.running": lambda: [],
        },
        "opts": {"id": "test-minion"},
    }


@pytest.mark.parametrize("target", ["9.1.0-123", "latest"])
def test_formula_component_targets_and_domain_release_are_separate(target):
    environment, context = _formula_environment(
        {
            "domain_name": "workload",
            "target_release": "9.1.0.0",
            "sequence": [{"type": "VCENTER", "target_version": target}],
        }
    )
    rendered = environment.get_template("vcf-upgrade/vcenter.sls").render(**context)
    arguments = yaml.safe_load(rendered)["vcf-upgrade-vcenter-upgrade"][
        "vcf_upgrade.component_upgraded"
    ]
    assert {"target_version": target} in arguments
    assert not any("target_release" in arg for arg in arguments)
    release = yaml.safe_load(
        environment.get_template("vcf-upgrade/domain-release.sls").render(**context)
    )
    assert {"target_release": "9.1.0.0"} in release["vcf-upgrade-domain-release"][
        "vcf_upgrade.domain_release_prepared"
    ]


def test_formula_component_does_not_inherit_target_release():
    environment, context = _formula_environment({"target_release": "9.1.0.0"})
    rendered = environment.get_template("vcf-upgrade/vcenter.sls").render(**context)
    arguments = yaml.safe_load(rendered)["vcf-upgrade-vcenter-upgrade"][
        "vcf_upgrade.component_upgraded"
    ]
    assert {"target_version": None} in arguments


@pytest.fixture
def release_provider(provider):
    """A domain with no selected release and one NSX association."""
    saved = {
        "domainId": "domain-1",
        "targetVersion": "",
        "targetSddcManagerVersion": "",
        "targetVxRailVersion": "",
        "patches": [],
        "isCustomizedBom": False,
    }
    domain = {"id": "domain-1", "nsxtCluster": {"id": "nsx-1"}}
    nsx = {"id": "nsx-1", "isShared": True, "domains": [{"id": "domain-1"}]}
    validation = {
        "id": "validation-1",
        "executionStatus": "COMPLETED",
        "resultStatus": "SUCCEEDED",
        "validationChecks": [{"name": "compatibility", "resultStatus": "SUCCEEDED"}],
    }

    def get(path):
        routes = {
            "/v1/releases/domains/domain-1": saved,
            "/v1/domains/domain-1": domain,
            "/v1/nsxt-clusters/nsx-1": nsx,
            "/v1/releases/domains/validations/validation-1": validation,
        }
        return deepcopy(routes[path])

    def patch(path, body, **kwargs):
        assert path == "/v1/releases/domains/domain-1"
        assert kwargs == {"expected": (200,)}
        saved.update(body)
        return {}

    provider.client.get.side_effect = get
    provider.client.post.return_value = deepcopy(validation)
    provider.client.patch.side_effect = patch
    return provider, saved, domain, nsx, validation


@pytest.mark.parametrize("previous_release", ["", "9.0.0.0"])
def test_prepare_release_validates_saves_and_is_idempotent(release_provider, previous_release):
    provider, saved, _, _, _ = release_provider
    if previous_release:
        saved.update(
            targetVersion=previous_release,
            targetSddcManagerVersion="9.0.0.0.24703748",
            patches=[{"productType": "SDDC_MANAGER", "version": "9.0.0.0.24703748"}],
        )

    assert provider.prepare_domain_release("9.0.2.0", "domain-1")["changed"] is True
    provider.client.post.assert_called_once_with(
        "/v1/releases/domains/domain-1/validations", {"targetVersion": "9.0.2.0"}, expected=(202,)
    )
    assert saved["targetVersion"] == "9.0.2.0"
    assert not provider.prepare_domain_release("9.0.2.0", "domain-1")["changed"]
    assert provider.client.post.call_count == provider.client.patch.call_count == 1


def test_prepare_release_test_mode_only_reads(release_provider):
    provider, saved, _, _, _ = release_provider
    saved["targetVersion"] = "9.0.0.0"

    assert provider.prepare_domain_release("9.0.2.0", "domain-1", dry_run=True)["changed"]
    assert saved["targetVersion"] == "9.0.0.0"
    provider.client.post.assert_not_called()
    provider.client.patch.assert_not_called()


@pytest.mark.parametrize(
    "target", [None, "", "latest", "9.0.0", "9.0.0-24733063", "9.0.0.0.24733063"]
)
def test_prepare_release_requires_exact_vcf_release(provider, target):
    with pytest.raises(ERROR, match="target_release"):
        provider.prepare_domain_release(target, "domain-1")
    provider.client.get.assert_not_called()
    provider.client.post.assert_not_called()


@pytest.mark.parametrize(
    "plan",
    [
        {"targetVersion": "9.0.0.0", "isCustomizedBom": True},
        {"targetVersion": "9.0.0.0", "upgradeSequence": {"optimizedMaintenanceWindow": True}},
        {"targetVersion": "9.0.0.0", "targetVxRailVersion": "9.0.0"},
        {"targetVersion": "", "patches": [{"productType": "NSX_T_MANAGER", "version": "9"}]},
    ],
)
def test_prepare_release_preserves_customized_and_incomplete_plans(release_provider, plan):
    provider, saved, _, _, _ = release_provider
    saved.update(plan)

    with pytest.raises(ERROR, match="customized or incomplete"):
        provider.prepare_domain_release("9.0.2.0", "domain-1")

    provider.client.post.assert_not_called()
    provider.client.patch.assert_not_called()


def test_matching_release_preserves_customized_plan(release_provider):
    provider, saved, _, _, _ = release_provider
    saved.update(targetVersion="9.0.0.0", isCustomizedBom=True, patches=[{"version": "custom"}])
    before = deepcopy(saved)
    assert not provider.prepare_domain_release("9.0.0.0", "domain-1")["changed"]
    assert saved == before
    provider.client.patch.assert_not_called()


@pytest.mark.parametrize(
    "associations", [[], [{"id": "other"}], [{"id": "domain-1"}, {"id": "other"}], [{}]]
)
def test_prepare_release_rejects_ambiguous_or_cross_domain_nsx(release_provider, associations):
    provider, _, _, nsx, _ = release_provider
    nsx["domains"] = associations
    with pytest.raises(ERROR, match="NSX association"):
        provider.prepare_domain_release("9.0.0.0", "domain-1")
    provider.client.post.assert_not_called()
    provider.client.patch.assert_not_called()


def test_prepare_release_does_not_require_nsx(release_provider):
    provider, _, domain, _, _ = release_provider
    domain.pop("nsxtCluster")
    assert provider.prepare_domain_release("9.0.0.0", "domain-1")["changed"]


def test_prepare_release_polls_validation(release_provider, monkeypatch):
    provider, saved, _, _, _ = release_provider
    provider.client.post.return_value = {"id": "validation-1", "executionStatus": "IN_PROGRESS"}
    monkeypatch.setattr(api.time, "sleep", Mock())
    assert provider.prepare_domain_release("9.0.0.0", "domain-1")["validationId"] == "validation-1"
    assert saved["targetVersion"] == "9.0.0.0"


@pytest.mark.parametrize(
    "execution_status,result_status",
    [
        ("COMPLETED", "WARNING"),
        ("COMPLETED", "FAILED"),
        ("COMPLETED", "UNKNOWN"),
        ("FAILED", "FAILED"),
        ("CANCELLED", "UNKNOWN"),
        ("UNKNOWN", "UNKNOWN"),
    ],
)
def test_prepare_release_validation_failure_does_not_save(
    release_provider, execution_status, result_status
):
    provider, saved, _, _, validation = release_provider
    saved["targetVersion"] = "9.0.0.0"
    validation.update(executionStatus=execution_status, resultStatus=result_status)
    validation["validationChecks"] = [
        {
            "name": "compatibility",
            "resultStatus": "FAILED",
            "errorResponse": {"errorCode": "INCOMPATIBLE_RELEASE"},
        }
    ]
    provider.client.post.return_value = validation
    with pytest.raises(ERROR, match="validation-1"):
        provider.prepare_domain_release("9.0.2.0", "domain-1")
    provider.client.patch.assert_not_called()
    assert saved["targetVersion"] == "9.0.0.0"


def test_prepare_release_validation_timeout_does_not_save(release_provider, monkeypatch):
    provider, _, _, _, validation = release_provider
    validation["executionStatus"] = "IN_PROGRESS"
    provider.client.post.return_value = validation
    monkeypatch.setattr(api.time, "monotonic", Mock(side_effect=[0, 0, 2]))
    with pytest.raises(ERROR, match="Timed out"):
        provider.prepare_domain_release("9.0.0.0", "domain-1", timeout=1)
    provider.client.patch.assert_not_called()


@pytest.mark.parametrize(
    "change,match",
    [
        (lambda saved, nsx: saved.update(targetVersion="9.1.0.0"), "changed during validation"),
        (lambda saved, nsx: nsx["domains"].append({"id": "domain-2"}), "NSX association"),
    ],
    ids=["release-plan", "nsx-scope"],
)
def test_prepare_release_does_not_save_when_state_changes_during_validation(
    release_provider, change, match
):
    provider, saved, _, nsx, validation = release_provider

    def validate(*args, **kwargs):
        change(saved, nsx)
        return validation

    provider.client.post.side_effect = validate
    with pytest.raises(ERROR, match=match):
        provider.prepare_domain_release("9.0.0.0", "domain-1")
    provider.client.patch.assert_not_called()


@pytest.mark.parametrize("persisted", [True, False])
def test_prepare_release_reconciles_uncertain_patch_without_retry(release_provider, persisted):
    provider, saved, _, _, _ = release_provider

    def patch(*args, **kwargs):
        if persisted:
            saved["targetVersion"] = "9.0.0.0"
        raise transport.SddcConnectionError("connection lost")

    provider.client.patch.side_effect = patch
    if persisted:
        assert provider.prepare_domain_release("9.0.0.0", "domain-1")["changed"]
    else:
        with pytest.raises(ERROR, match="outcome unknown"):
            provider.prepare_domain_release("9.0.0.0", "domain-1")
    assert provider.client.patch.call_count == 1


@pytest.mark.parametrize(
    "override",
    [
        {"bundleId": "wrong-bundle"},
        {"status": "PENDING"},
        {"status": "SCHEDULED"},
        {"resource": {"resourceId": "other", "type": "DOMAIN"}},
        {"resource": {"resourceId": "domain-1", "type": "CLUSTER"}},
    ],
)
def test_fresh_upgrade_requires_exact_server_applicability(provider, override):
    provider.client.elements.return_value = [
        {
            "bundleId": "bundle-1",
            "resource": {"resourceId": "domain-1", "type": "DOMAIN"},
            "status": "AVAILABLE",
            **override,
        }
    ]
    provider.client.get.return_value = {"targetVersion": "9.0.0.0"}
    with pytest.raises(ERROR, match="DEFERRED|PENDING"):
        provider.create_upgrade(
            "domain-1",
            "bundle-1",
            "9.0.0-123",
            "VCENTER",
            draft_mode=False,
            schedule_for_later=False,
        )
    provider.client.post.assert_not_called()


def test_applicability_reports_blocking_error_codes(provider):
    provider.client.elements.return_value = [
        {
            "resource": {"resourceId": "domain-1", "type": "DOMAIN"},
            "status": "ERROR",
            "errors": [{"errorCode": "CANNOT_REACH_TARGET_VERSION_BY_VVS"}],
        }
    ]
    decision = provider.assess_upgrade("NSX_T_MANAGER", "domain-1", bundle(), {})
    with pytest.raises(ERROR, match="CANNOT_REACH_TARGET_VERSION_BY_VVS"):
        decision.check("NSX_T_MANAGER", "domain-1", "bundle-1")


def test_prepare_release_execution_and_state_use_pillar_and_test_mode(
    release_provider, tmp_path, monkeypatch
):
    provider, saved, _, _, _ = release_provider
    orch = orchestration.VcfUpgradeOrchestrator(provider, cachedir=tmp_path)
    monkeypatch.setattr(execution, "_orch", lambda **kwargs: orch)
    monkeypatch.setattr(
        execution,
        "__opts__",
        {
            "pillar": {
                "saltext.vcf": {
                    "vcf_upgrade": {
                        "target_release": "9.0.0.0",
                        "domain_id": "domain-1",
                    }
                }
            }
        },
        raising=False,
    )
    monkeypatch.setattr(states, "__opts__", {"test": True}, raising=False)
    monkeypatch.setattr(
        states,
        "__salt__",
        {"vcf_upgrade.prepare_domain_release": execution.prepare_domain_release},
        raising=False,
    )
    result = states.domain_release_prepared("release", dry_run=False)
    assert result["result"] is None
    assert result["changes"]["targetRelease"] == "9.0.0.0"
    assert saved["targetVersion"] == ""
    monkeypatch.setattr(states, "__opts__", {"test": False}, raising=False)
    assert states.domain_release_prepared("release")["result"] is True
    assert states.domain_release_prepared("release")["changes"] == {}


def test_sequence_missing_component_target_does_not_inherit_release(workflow, monkeypatch):
    orch, provider = workflow
    monkeypatch.setattr(execution, "_orch", lambda **kwargs: orch)
    monkeypatch.setattr(
        execution,
        "_u",
        lambda: {
            "target_release": "9.0.0.0",
            "domain_id": "domain-1",
            "sequence": [{"type": "VCENTER"}],
        },
    )
    with pytest.raises(ERROR, match="exact target build"):
        execution.run_sequence()
    provider.create_upgrade.assert_not_called()


def test_prepare_release_lock_prevents_parallel_validation(release_provider, tmp_path, monkeypatch):
    provider, _, _, _, _ = release_provider
    orch = orchestration.VcfUpgradeOrchestrator(provider, cachedir=tmp_path)
    monkeypatch.setattr(execution, "_orch", lambda **kwargs: orch)
    monkeypatch.setattr(execution, "_u", lambda: {})
    with orch.manager_lock():
        with pytest.raises(ERROR, match="Another VCF upgrade"):
            execution.prepare_domain_release("9.0.0.0", domain_id="domain-1")
    provider.client.get.assert_not_called()
    provider.client.post.assert_not_called()


@pytest.mark.parametrize(
    "selector,configured,expected",
    [
        ({}, {"domain_id": "domain-1"}, "domain-1"),
        ({}, {"domain_name": "workload"}, "domain-2"),
        ({"domain_name": "workload"}, {"domain_id": "domain-1"}, "domain-2"),
        ({"domain_id": "domain-1", "domain_name": "ignored"}, {}, "domain-1"),
    ],
)
@pytest.mark.parametrize("saved_release", ["9.0.0.0", ""])
def test_get_domain_release_reads_saved_state_instead_of_desired_pillar(
    provider, monkeypatch, selector, configured, expected, saved_release
):
    saved = {"domainId": expected, "targetVersion": saved_release, "patches": []}
    provider.client.elements.return_value = [{"id": "domain-2", "name": "workload"}]
    provider.client.get.return_value = saved
    connection = Mock(return_value=provider)
    monkeypatch.setattr(execution, "_provider", connection)
    monkeypatch.setattr(execution, "_u", lambda: {"target_release": "9.1.0.0", **configured})
    assert execution.get_domain_release(profile="lab", **selector) == saved
    connection.assert_called_once_with(profile="lab")
    provider.client.get.assert_called_once_with(f"/v1/releases/domains/{expected}")
    provider.client.post.assert_not_called()
    provider.client.patch.assert_not_called()


@pytest.mark.parametrize("component", ["HCX", "VCENTER"])
@pytest.mark.parametrize(
    "status, partial, expected",
    [
        ("AVAILABLE", False, "AVAILABLE"),
        ("PENDING", False, "PENDING"),
        ("SUCCESS", False, "COMPLETED"),
        ("NOT_NEEDED", False, "COMPLETED"),
        ("SUCCESS", True, "DEFERRED"),
        ("IN_PROGRESS", False, "IN_PROGRESS"),
    ],
)
def test_domain_bundle_assessment(provider, component, status, partial, expected):
    row = dict(bundle(component=component), applicabilityStatus=status, isPartiallyUpgraded=partial)
    provider.client.elements.side_effect = [[row], []]
    assert provider.assess_upgrade(component, "domain-1", row, {}).status == expected


@pytest.mark.parametrize(
    "status, result",
    [
        ("APPLICABLE", "AVAILABLE"),
        ("NOT_APPLICABLE", "BLOCKED"),
        ("IN_PROGRESS", "IN_PROGRESS"),
        ("SCHEDULED", "IN_PROGRESS"),
    ],
)
def test_manager_uses_dedicated_applicability(provider, status, result):
    provider.client.elements.return_value = [
        {"sddcManagerBundle": {"id": "other"}, "applicabilityStatus": "APPLICABLE"},
        {"sddcManagerBundle": {"id": "bundle-1"}, "applicabilityStatus": status},
    ]
    assert provider.assess_upgrade("SDDC_MANAGER", "domain-1", bundle(), {}).status == result
    provider.client.elements.assert_called_once_with("/v1/sddc-manager/upgradables")


def test_missing_manager_release_does_not_authorize_submission(provider):
    provider.client.elements.return_value = []
    with pytest.raises(ERROR, match="DEFERRED"):
        provider.create_upgrade(
            "domain-1", "bundle-1", "9.1.0-123", "SDDC_MANAGER", schedule_for_later=False
        )
    provider.client.post.assert_not_called()


@pytest.mark.parametrize(
    "remaining, expected",
    [(["h1"], "AVAILABLE"), (["h2"], "DEFERRED"), ([], "DEFERRED")],
)
def test_cluster_preview_checks_only_selected_cluster(provider, remaining, expected):
    row = dict(bundle(component="HOST"), applicabilityStatus="NOT_NEEDED")
    provider.client.elements.side_effect = [[row], []]
    provider.client.get.side_effect = [
        {
            "bundle": {"id": "bundle-1"},
            "domain": {"id": "domain-1"},
            "upgradeItems": [
                {"resourceId": host, "bundleComponentType": "ESX_HOST"} for host in remaining
            ],
        },
        {
            "id": "cluster-1",
            "domain": {"id": "domain-1"},
            "status": "ACTIVE",
            "hosts": [{"id": "h1"}],
        },
    ]
    options = {"cluster_id": "cluster-1", "personality_id": "p-1"}
    assert provider.assess_upgrade("HOST", "domain-1", row, options).status == expected
    assert provider.client.get.call_args_list[0].args == (
        "/v1/upgrades/preview",
        {"domainId": "domain-1", "bundleId": "bundle-1"},
    )


def test_preview_requires_download_and_matching_scope(provider):
    provider.client.elements.return_value = []
    options = {"cluster_id": "c", "personality_id": "p"}
    pending = bundle(component="HOST", status="PENDING")
    assert provider.assess_upgrade("HOST", "d", pending, options).status == "DEFERRED"
    provider.client.get.assert_not_called()
    provider.client.get.return_value = {
        "bundle": {"id": "bundle-1"},
        "domain": {"id": "other"},
        "upgradeItems": [],
    }
    with pytest.raises(ERROR, match="mismatched upgrade preview"):
        provider.assess_upgrade("HOST", "d", bundle(component="HOST"), options)


@pytest.mark.parametrize("version", [(9, 0), (9, 1)])
@pytest.mark.parametrize(
    "edge, expected",
    [
        ("AVAILABLE", "AVAILABLE"),
        ("COMPLETED", "COMPLETED"),
        ("ERROR", "BLOCKED"),
        ("INPROGRESS", "IN_PROGRESS"),
        ("SCHEDULED", "IN_PROGRESS"),
    ],
)
def test_edge_resources_override_successful_history(provider, version, edge, expected):
    provider.manager_version.return_value = version
    provider.client.elements.return_value = []
    provider.client.get.return_value = {
        "domainId": "d",
        "bundleId": "bundle-1",
        "nsxtEdgeClusters": [
            {"id": "e1", "upgradeStatus": "COMPLETED"},
            {"id": "e2", "upgradeStatus": edge},
        ],
        "nsxtManagerCluster": {"id": "m", "upgradeStatus": "COMPLETED"},
    }
    assert provider.assess_upgrade("NSX_EDGE", "d", bundle(), {}).status == expected


def test_nsx_finalization_is_separate_from_manager_completion(provider):
    provider.client.elements.return_value = []
    provider.client.get.return_value = {
        "domainId": "d",
        "bundleId": "bundle-1",
        "nsxtManagerCluster": {"id": "m", "upgradeStatus": "COMPLETED"},
        "nsxtEdgeClusters": [{"id": "e", "upgradeStatus": "COMPLETED"}],
        "nsxtFinalize": {"id": "f", "upgradeStatus": "AVAILABLE"},
    }
    assert provider.assess_upgrade("NSX_T_MANAGER", "d", bundle(), {}).status == "COMPLETED"
    assert provider.assess_upgrade("NSX_EDGE", "d", bundle(), {}).status == "AVAILABLE"


def test_nsx_resource_endpoint_rejection_propagates(provider):
    provider.client.elements.return_value = []
    error = transport.SddcHttpError(
        "GET", "/v1/upgradables/domains/d/nsxt", 404, error_code="BUNDLE_NOT_APPLICABLE"
    )
    provider.client.get.side_effect = error

    with pytest.raises(transport.SddcHttpError) as caught:
        provider.assess_upgrade("NSX_EDGE", "d", bundle(), {"cluster_id": "edge-a"})

    assert caught.value is error
    provider.client.get.assert_called_once_with(
        "/v1/upgradables/domains/d/nsxt", {"bundleId": "bundle-1"}
    )


def test_latest_personality_wins_over_stale_success(provider):
    def detail(personality, end):
        return {
            "bundleId": "b",
            "resourceType": "CLUSTER",
            "status": "COMPLETED_WITH_SUCCESS",
            "resourceUpgradeSpecs": [
                {"resourceId": "c", "personalitySpec": {"personalityId": personality}}
            ],
            "endTime": end,
        }

    provider.client.elements.side_effect = lambda path, params: (
        [{"id": "newer"}, {"id": "older"}] if path == "/v1/upgrades" else []
    )
    provider.upgrade_status = Mock(side_effect=[detail("new", 20), detail("old", 10)] * 2)
    assert (
        provider.find_upgrade("d", "b", "HOST", {"cluster_id": "c", "personality_id": "old"})
        is None
    )
    assert (
        provider.find_upgrade("d", "b", "HOST", {"cluster_id": "c", "personality_id": "new"})["id"]
        == "newer"
    )


def test_completed_upgrade_reports_inventory_after_rechecking_applicability(workflow):
    orch, provider = workflow
    provider.find_upgrade.return_value = {"id": "u", "status": "COMPLETED_WITH_SUCCESS"}
    _stage(orch, "VCENTER", "report")
    provider.validate_post_upgrade.assert_called_once()
    assert provider.assess_upgrade.call_args.kwargs["completed"]
    provider.create_upgrade.assert_not_called()


@pytest.mark.parametrize("stage", ["report", "all"])
def test_stale_edge_success_cannot_hide_remaining_work(workflow, stage):
    orch, provider = workflow
    history = {"id": "old", "status": "COMPLETED_WITH_SUCCESS"}
    provider.find_upgrade.return_value = history
    provider.assess_upgrade.side_effect = None
    provider.assess_upgrade.return_value = Assessment("AVAILABLE", "edge resources")

    if stage == "report":
        with pytest.raises(ERROR, match="completion unconfirmed"):
            _stage(orch, "NSX_EDGE", stage)
        provider.create_upgrade.assert_not_called()
    else:
        provider.wait_upgrade.side_effect = ERROR("new work submitted")
        with pytest.raises(ERROR, match="new work submitted"):
            _run_sequence(orch, ["NSX_EDGE"], stage=stage)
        provider.create_upgrade.assert_called_once()


def test_downloaded_host_with_empty_preview_can_validate_its_personality(provider):
    provider.client.elements.side_effect = [
        [],
        [
            {
                "bundleId": "bundle-1",
                "resource": {"type": "DOMAIN", "resourceId": "d"},
                "status": "PENDING",
                "softwareComponents": [],
            }
        ],
    ]
    provider.client.get.side_effect = [
        {"bundle": {"id": "bundle-1"}, "domain": {"id": "d"}, "upgradeItems": []},
        {"id": "c", "domain": {"id": "d"}, "hosts": [{"id": "h"}], "status": "ACTIVE"},
    ]
    assert provider.assess_upgrade("HOST", "d", bundle(), {"cluster_id": "c"}).status == "DEFERRED"


def test_read_only_deferred_assessment_has_no_side_effects(workflow):
    orch, provider = workflow
    provider.assess_upgrade = Mock(return_value=Assessment("DEFERRED", "preview"))
    result = _run_sequence(orch, ["VCENTER"], dry_run=True)
    assert result["data"]["sequence"][0]["status"] == "DEFERRED"
    assert "deferred" in result["comment"]
    provider.client.patch.assert_not_called()
    provider.create_upgrade.assert_not_called()
    provider.start_precheck.assert_not_called()


@pytest.mark.parametrize(
    "components",
    [[{"type": "HOST"}], [{"type": "ESX_HOST"}]],
)
def test_host_pending_status_blocks_submission(provider, components):
    provider.client.elements.side_effect = [
        [dict(bundle(component="HOST"), applicabilityStatus="NOT_NEEDED")],
        [
            {
                "resource": {"type": "DOMAIN", "resourceId": "d"},
                "status": "PENDING",
                "bundleId": "bundle-1",
                "softwareComponents": components,
            }
        ],
    ]
    assert provider.assess_upgrade("HOST", "d", bundle(), {"cluster_id": "c"}).status == "PENDING"
    provider.client.get.assert_not_called()


def test_90_full_nsx_includes_all_edges_when_selection_empty(provider):
    provider.manager_version.return_value = (9, 0)
    provider.client.elements.return_value = []
    provider.client.get.return_value = {
        "domainId": "d",
        "bundleId": "bundle-1",
        "nsxtManagerCluster": {"id": "m", "upgradeStatus": "COMPLETED"},
        "nsxtHostClusters": [{"id": "h", "upgradeStatus": "COMPLETED"}],
        "nsxtEdgeClusters": [{"id": "e", "upgradeStatus": "AVAILABLE"}],
    }
    assert provider.assess_upgrade("NSX_T_MANAGER", "d", bundle(), {}).status == "AVAILABLE"


def test_ordered_sequence_rechecks_pending_when_component_turn_arrives(workflow):
    orch, provider = workflow

    def status(component, domain, bundle, options, *, completed=False):
        if component == "VCENTER":
            assert provider.wait_upgrade.called
        return Assessment("COMPLETED" if completed else "AVAILABLE", "server")

    provider.assess_upgrade.side_effect = status
    assert _run_sequence(orch, ["SDDC_MANAGER", "VCENTER"])["changed"]
    assert provider.create_upgrade.call_count == 2


def test_upgrade_rejection_propagates(workflow):
    orch, provider = workflow
    error = transport.SddcHttpError("POST", "/v1/upgrades", 400, "Upgrade rejected")
    provider.create_upgrade.side_effect = error

    with pytest.raises(transport.SddcHttpError) as caught:
        _run_sequence(orch, ["NSX_EDGE"])

    assert caught.value is error
    provider.create_upgrade.assert_called_once()
    provider.execute_upgrade.assert_not_called()
