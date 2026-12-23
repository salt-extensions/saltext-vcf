"""Regression tests for API payloads, fail-closed execution and safe resume."""

import json
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

from saltext.vcf.clients import vcf_upgrade as api
from saltext.vcf.modules import vcf_upgrade as execution
from saltext.vcf.states import vcf_upgrade as states
from saltext.vcf.utils import vcf_upgrade_orchestrator as orchestration
from saltext.vcf.utils import vcf_upgrade_transport as transport

ERROR = transport.CommandExecutionError


@pytest.fixture
def provider():
    obj = api.VcfUpgradeProvider("manager.test", "user", "secret")
    obj.client = Mock(base_url="https://manager.test")
    return obj


def bundle(version="9.1.0-123", status="SUCCESSFUL", component="SDDC_MANAGER", bid="bundle-1"):
    return {
        "id": bid,
        "version": version,
        "downloadStatus": status,
        "components": [{"type": component, "toVersion": "9.1.0.0-456"}],
    }


def response(status=200, data=None, text=None):
    obj = Mock(status_code=status)
    obj.text = json.dumps(data or {}) if text is None else text
    obj.json.return_value = data or {}
    return obj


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
    "host", ["http://manager.test", "https://u:p@manager.test", "https://manager.test/path"]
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
    assert [call.kwargs["params"] for call in client.get.call_args_list] == [
        None,
        {"pageNumber": last},
    ]


@pytest.mark.parametrize("start", [0, 3])
def test_pagination_rejects_a_start_outside_the_reported_range(start):
    client = transport.SddcManagerClient("manager.test", "u", "secret")
    client.get = Mock(
        return_value={"elements": [1], "pageMetadata": {"pageNumber": 1, "totalPages": 2}}
    )

    with pytest.raises(ERROR, match="Invalid starting page"):
        client.elements("/v1/bundles", {"pageNumber": start})
    client.get.assert_called_once_with("/v1/bundles", params=None)


def test_pagination_rejects_a_repeated_page_on_the_final_request():
    client = transport.SddcManagerClient("manager.test", "u", "secret")
    client.get = Mock(
        return_value={"elements": [1], "pageMetadata": {"pageNumber": 1, "totalPages": 2}}
    )

    with pytest.raises(ERROR, match="Invalid pagination"):
        client.elements("/v1/bundles")
    assert [call.kwargs["params"] for call in client.get.call_args_list] == [
        None,
        {"pageNumber": 2},
    ]


def test_pagination_accepts_an_unpaginated_response():
    client = transport.SddcManagerClient("manager.test", "u", "secret")
    client.get = Mock(return_value={"elements": [1]})

    assert client.elements("/v1/bundles") == [1]
    client.get.assert_called_once_with("/v1/bundles", params=None)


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
    assert provider.list_target_versions(domain_id="domain-1", current_version="9.0.2.0") == [
        "9.1.0.0"
    ]


def test_patch_precision_and_exact_build():
    assert api._version_match("9.1.0.0", "9.1.0-123")
    assert not api._version_match("9.1.0.1", "9.1.0.2-123")
    assert not api._version_match("9.1.0-1", "9.1.0-2")


def test_bundle_ambiguity_includes_not_yet_downloaded_builds(provider):
    provider.client.elements.return_value = [bundle(), bundle("9.1.0-999", "AVAILABLE")]
    with pytest.raises(ERROR, match="Multiple"):
        provider.find_bundle("SDDC_MANAGER", "9.1.0", "SUCCESSFUL")


def test_duplicate_identical_bundle_rows_are_safe(provider):
    provider.client.elements.return_value = [bundle(), bundle()]
    assert provider.find_bundle("SDDC_MANAGER", "9.1.0")["id"] == "bundle-1"


def test_different_ids_same_status_selects_the_first(provider):
    provider.client.elements.return_value = [bundle(), bundle(bid="bundle-2")]
    assert provider.find_bundle("SDDC_MANAGER", "9.1.0")["id"] == "bundle-1"


def test_duplicate_build_prefers_the_downloaded_entry(provider):
    provider.client.elements.return_value = [
        bundle(status="PENDING", bid="bundle-pending"),
        bundle(status="SUCCESSFUL", bid="bundle-done"),
    ]
    assert provider.find_bundle("SDDC_MANAGER", "9.1.0")["id"] == "bundle-done"


def test_duplicate_build_with_no_downloaded_entry_selects_the_first(provider):
    provider.client.elements.return_value = [
        bundle(status="PENDING", bid="bundle-1"),
        bundle(status="PENDING", bid="bundle-2"),
    ]
    assert provider.find_bundle("SDDC_MANAGER", "9.1.0")["id"] == "bundle-1"


@pytest.mark.parametrize("status", ["SUCCESSFUL", "IN_PROGRESS", "SCHEDULED"])
def test_download_does_not_retrigger_existing_or_active_bundle(provider, status):
    provider.client.elements.return_value = [bundle(status=status)]
    assert provider.ensure_bundle_download("SDDC_MANAGER", "9.1.0")["changed"] is False
    provider.client.patch.assert_not_called()


def test_download_patch_payload(provider):
    provider.client.elements.return_value = [bundle(status="AVAILABLE")]
    assert provider.ensure_bundle_download("SDDC_MANAGER", "9.1.0")["changed"]
    provider.client.patch.assert_called_once_with(
        "/v1/bundles/bundle-1", {"bundleDownloadSpec": {"downloadNow": True}}
    )


@pytest.mark.parametrize("component", ["SDDC_MANAGER", "NSX_T_MANAGER", "VCENTER", "HOST"])
def test_create_payloads(provider, component):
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
    result = provider.create_upgrade("domain-1", "bundle-1", "9.1.0-123", component, **options)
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
        assert payload["vcenterUpgradeUserInputSpecs"] == [
            {"resourceId": "domain-1", "upgradeMechanism": "InPlace"}
        ]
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
        vcenter_upgrade_mechanism="ReducedDowntimeMigration",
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


def test_vcenter_rdu_automatic_network_payload(provider):
    assert _rdu_payload(provider) == {"networkMode": "AUTOMATIC"}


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
                {"type": "HCX", "imageType": image_type, "toVersion": "9.2.0.0.25892579"}
            ],
        }

    provider.client.elements.return_value = [
        bundle("patch", "PATCH", "PENDING"),
        bundle("install", "INSTALL", "SUCCESSFUL"),
    ]
    assert provider.find_bundle("HCX", "9.2.0-12345678")["id"] == "patch"
    assert provider.find_bundle("HCX", "9.2.0-12345678", "SUCCESSFUL") is None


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
        {"draft_mode": True},
        {"component_type": "NSX_T_MANAGER", "draft_mode": False},
        {"schedule_for_later": True},
        {"component_type": "HOST"},
    ],
)
def test_create_invalid_arguments_never_submit(provider, kwargs):
    with pytest.raises(ERROR):
        provider.create_upgrade("domain-1", "bundle-1", "9.1.0-123", **kwargs)
    provider.client.post.assert_not_called()


def test_scheduled_creation(provider):
    provider.client.post.return_value = {"id": "upgrade-1"}
    provider.create_upgrade(
        "domain-1",
        "bundle-1",
        "9.1.0-123",
        schedule_for_later=True,
        scheduled_timestamp="2030-01-01T00:00:00Z",
    )
    spec = provider.client.post.call_args.args[1]["resourceUpgradeSpecs"][0]
    assert spec["upgradeNow"] is False
    assert spec["scheduledTimestamp"] == "2030-01-01T00:00:00Z"


def test_execute_is_idempotent_and_rejects_failure(provider):
    provider.client.get.return_value = {"status": "IN_PROGRESS"}
    assert provider.execute_upgrade("upgrade-1")["changed"] is False
    provider.client.patch.assert_not_called()
    provider.client.get.return_value = {"status": "FAILED"}
    with pytest.raises(ERROR):
        provider.execute_upgrade("upgrade-1")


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
                    "resourceId": "resource-1",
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

    with pytest.raises(ERROR, match="no SDDC Manager resource"):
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
    info = {"errorCode": "BASELINER_TARGET_STATE_VALIDATION.info", "context": {"severity": "INFO"}}
    provider.client.get.return_value = {
        "status": "COMPLETED_WITH_SUCCESS",
        "validationResult": {**info, "nestedErrors": [info]},
        "presentedArtifactsMap": {
            "validation-domain-summary": [{"criticalGapsCount": 0.0, "errorValidationsCount": 0.0}]
        },
    }
    result = provider.wait_precheck("run-1", timeout=1, interval=0.01)
    assert result["failed"] is False and result["issues"] == []


@pytest.mark.parametrize(
    ("warning_fields", "remediations"),
    [
        pytest.param(
            {
                "errorCode": "bundle.warning",
                "message": "Bundle needs attention",
                "remediationMessage": "Check the depot",
            },
            [{"message": "Check the depot"}],
            id="9.0-error",
        ),
        pytest.param(
            {
                "remediationMessage": "Verify the depot credentials",
                "remediations": [{"message": "Verify the depot URL"}],
                "notifications": [
                    {
                        "severity": "WARNING",
                        "message": "Bundle needs attention",
                        "remediations": [
                            {"message": "Check the depot", "link": "https://example.com/depot"},
                            {"message": "Download the bundle"},
                        ],
                    }
                ],
            },
            [
                {"message": "Check the depot", "link": "https://example.com/depot"},
                {"message": "Download the bundle"},
                {"message": "Verify the depot URL"},
                {"message": "Verify the depot credentials"},
            ],
            id="9.1-notification",
        ),
        pytest.param(
            {
                "errorCode": "bundle.info",
                "context": {
                    "severity": "INFO",
                    "importanceLevel": "WARNING",
                    "validationName": "Upgrade bundle validation",
                },
                "remediationMessage": "Check the depot",
                "remediationUrl": "https://example.com/depot",
                "notifications": [{"severity": "WARNING", "message": "Bundle needs attention"}],
            },
            [{"message": "Check the depot", "link": "https://example.com/depot"}],
            id="9.1-notification-with-parent-remediation",
        ),
    ],
)
def test_precheck_reports_importance_and_severity_for_each_finding(
    provider, warning_fields, remediations
):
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
                    "context": {
                        "severity": "WARNING",
                        "importanceLevel": "WARNING",
                        "validationName": "Upgrade bundle validation",
                    },
                    **warning_fields,
                },
            ],
        },
    }
    result = provider.precheck_status("run-1")
    aggregate, backup, bundle = result["issues"]
    assert aggregate["validationName"] is None
    assert aggregate["remediations"] == []
    assert backup == {
        "severity": "ERROR",
        "resource": None,
        "validationName": "vCenter backup",
        "importanceLevel": "CRITICAL",
        "validationStatus": "VALIDATION_FAILED",
        "message": "Backup missing",
        "remediations": [{"message": "Perform a backup"}],
    }
    assert bundle == {
        "severity": "WARNING",
        "resource": None,
        "validationName": "Upgrade bundle validation",
        "importanceLevel": "WARNING",
        "validationStatus": None,
        "message": "Bundle needs attention",
        "remediations": remediations,
    }
    with pytest.raises(ERROR) as exc:
        provider.wait_precheck("run-1", timeout=1, interval=0.01)
    assert "vCenter backup (severity=ERROR, importance=CRITICAL)" in str(exc.value)
    assert "Upgrade bundle validation (severity=WARNING, importance=WARNING)" in str(exc.value)


def test_orchestrator_precheck_failure_distinguishes_warnings(workflow):
    orch, provider = workflow
    provider.wait_precheck.return_value = {
        "failed": True,
        "issues": [
            {"severity": "ERROR", "importanceLevel": "CRITICAL", "validationName": "backup"},
            {"severity": "WARNING", "importanceLevel": "WARNING", "validationName": "bundle"},
        ],
    }
    with pytest.raises(ERROR) as exc:
        orch._precheck_before_create(
            {},
            "SDDC_MANAGER",
            {"domainId": "d", "bundleId": "b"},
            "SDDC_MANAGER",
            {"precheck_timeout_seconds": 10, "poll_interval_seconds": 1},
        )
    assert "backup (severity=ERROR, importance=CRITICAL)" in str(exc.value)
    assert "bundle (severity=WARNING, importance=WARNING)" in str(exc.value)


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
    "status", ["FAILED", "CANCELLED", "COMPLETED_WITH_FAILURE", "COMPLETED_WITH_WARNING", "SKIPPED"]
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


@pytest.fixture
def workflow(provider, tmp_path):
    provider.find_bundle = Mock(return_value=bundle())
    provider.management_domain_id = Mock(return_value="domain-1")
    provider.plan = Mock(
        return_value={"domainId": "domain-1", "bundleId": "bundle-1", "targetVersion": "9.1.0-123"}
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
    orch = orchestration.VcfUpgradeOrchestrator(
        provider, checkpoint_file=str(tmp_path / "checkpoint.json")
    )
    return orch, provider


def test_single_component_runs_and_rerun_skips(workflow):
    orch, obj = workflow
    assert orch.full_upgrade("SDDC_MANAGER", "9.1.0-123")["changed"] is True
    assert orch.full_upgrade("SDDC_MANAGER", "9.1.0-123")["changed"] is False
    obj.create_upgrade.assert_called_once()
    assert obj.validate_post_upgrade.call_count == 2


def test_post_upgrade_validation_retries_transient_connection_error(workflow, monkeypatch):
    orch, obj = workflow
    monkeypatch.setattr(orchestration.time, "sleep", lambda _s: None)
    obj.validate_post_upgrade.side_effect = [
        orchestration.SddcConnectionError("connection failed"),
        {"healthy": True},
    ]
    result = orch.full_upgrade("SDDC_MANAGER", "9.1.0-123")
    assert result["data"]["sequence"][0]["status"] == "COMPLETED"
    assert obj.validate_post_upgrade.call_count == 2


def test_post_upgrade_validation_does_not_retry_client_error(workflow, monkeypatch):
    orch, obj = workflow
    monkeypatch.setattr(orchestration.time, "sleep", lambda _s: None)
    obj.validate_post_upgrade.side_effect = orchestration.SddcHttpError("GET", "/v1/x", 404)
    with pytest.raises(orchestration.SddcHttpError):
        orch.full_upgrade("SDDC_MANAGER", "9.1.0-123")
    assert obj.validate_post_upgrade.call_count == 1


def test_sddc_manager_precheck_runs_before_create(workflow):
    orch, obj = workflow
    calls = []
    obj.start_precheck.side_effect = lambda *a, **k: calls.append("precheck") or {
        "checkSetId": "run-1"
    }
    obj.create_upgrade.side_effect = lambda **k: calls.append("create") or {
        "upgradeId": "upgrade-1",
        "draftModeUsed": False,
    }
    orch.full_upgrade("SDDC_MANAGER", "9.1.0-123")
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
        orch.full_upgrade("SDDC_MANAGER", "9.1.0-123")
    obj.create_upgrade.assert_not_called()
    obj.wait_precheck.return_value = {"failed": False}
    orch.full_upgrade("SDDC_MANAGER", "9.1.0-123")
    assert obj.start_precheck.call_count == 2
    obj.create_upgrade.assert_called_once()


def test_resume_after_monitor_failure_reuses_upgrade_id(workflow):
    orch, obj = workflow
    obj.wait_upgrade.side_effect = ERROR("interrupted")
    with pytest.raises(ERROR):
        orch.full_upgrade("SDDC_MANAGER", "9.1.0-123")
    obj.wait_upgrade.side_effect = None
    assert orch.full_upgrade("SDDC_MANAGER", "9.1.0-123")["changed"] is False
    obj.create_upgrade.assert_called_once()


def test_unknown_creation_outcome_requires_reconciliation(workflow):
    orch, obj = workflow
    obj.create_upgrade.side_effect = transport.SddcConnectionError("lost response")
    with pytest.raises(ERROR):
        orch.full_upgrade("SDDC_MANAGER", "9.1.0-123")
    with pytest.raises(ERROR, match="outcome is unknown"):
        orch.full_upgrade("SDDC_MANAGER", "9.1.0-123")
    obj.create_upgrade.assert_called_once()


def test_checkpoint_rejects_changed_target_and_corruption(workflow):
    orch, obj = workflow
    orch.full_upgrade("SDDC_MANAGER", "9.1.0-123")
    with pytest.raises(ERROR, match="different"):
        orch.full_upgrade("SDDC_MANAGER", "9.2.0-999")
    with open(orch.checkpoint_file, "w", encoding="utf-8") as stream:
        stream.write("{")
    with pytest.raises(ERROR, match="Cannot read checkpoint"):
        orch.full_upgrade("SDDC_MANAGER", "9.1.0-123")
    obj.create_upgrade.assert_called_once()


def test_create_only_draft_then_resume_full_workflow(workflow):
    orch, obj = workflow
    obj.create_upgrade.return_value["draftModeUsed"] = True
    seq = [{"type": "NSX_T_MANAGER"}]
    assert orch.sequence(seq, "9.1.0-123", create_only=True)["changed"]
    obj.execute_upgrade.assert_not_called()
    assert orch.sequence(seq, "9.1.0-123")["changed"]
    obj.create_upgrade.assert_called_once()
    obj.start_precheck.assert_called_once()
    obj.execute_upgrade.assert_called_once()


def test_skip_inapplicable_skips_absent_or_current_component(workflow):
    orch, obj = workflow
    obj.inapplicable_reason = Mock(return_value="NSX is not deployed in the domain")
    spec = {"type": "NSX_EDGE", "skip_inapplicable": True}
    result = orch.sequence([spec], "9.1.0-123")
    assert result["changed"] is False
    assert result["data"]["sequence"][0]["skipped"] is True
    obj.create_upgrade.assert_not_called()
    obj.find_bundle.assert_called_once_with("NSX_EDGE", "9.1.0-123")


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
            orch.sequence([spec], "9.1.0-123", stage="precheck")
        obj.create_upgrade.reset_mock()

    checkpoint = orch._load()
    obj.client.get.return_value = {"hcxManagers": []}
    for stage in ("validate", "precheck", "upgrade", "report"):
        result = orch.sequence([spec], "9.1.0-123", stage=stage)
        assert result["changed"] is False
        assert (
            result["comment"] == "VCF upgrade skipped for HCX (HCX is not deployed in the domain)"
        )

    assert orch._load() == checkpoint
    obj.create_upgrade.assert_not_called()
    obj.start_precheck.assert_not_called()
    if previous_create_attempt:
        obj.client.get.return_value = {"hcxManagers": [{"id": "hcx-1"}]}
        with pytest.raises(ERROR, match="submission outcome is unknown"):
            orch.sequence([spec], "9.1.0-123", stage="precheck")
        obj.create_upgrade.assert_not_called()


def test_skip_inapplicable_runs_when_applicable_and_resumes_started_component(workflow):
    orch, obj = workflow
    obj.inapplicable_reason = Mock(return_value=None)
    spec = {"type": "SDDC_MANAGER", "skip_inapplicable": True}
    assert orch.sequence([spec], "9.1.0-123")["changed"] is True
    obj.create_upgrade.assert_called_once()
    # Checkpointed progress is never re-evaluated; the finished component is just verified.
    obj.inapplicable_reason.reset_mock()
    assert orch.sequence([spec], "9.1.0-123")["changed"] is False
    obj.inapplicable_reason.assert_not_called()
    obj.create_upgrade.assert_called_once()


def completed_edge_upgrade():
    return {
        "id": "edge-upgrade-1",
        "status": "COMPLETED_WITH_SUCCESS",
        "bundleId": "bundle-1",
        "resourceUpgradeSpecs": [{"type": "DOMAIN", "resourceId": "domain-1"}],
        "nsxtUpgradeUserInputSpec": {
            "nsxtUpgradeOptions": {"isMpUpgrade": False, "isDatapathApplianceUpgrade": True}
        },
    }


@pytest.mark.parametrize("previous_create_attempt", [False, True])
def test_completed_edge_upgrade_is_skipped_on_another_minion(workflow, previous_create_attempt):
    orch, obj = workflow
    spec = {"type": "NSX_EDGE", "skip_inapplicable": True}
    obj.client.get.return_value = {"nsxtCluster": {"id": "nsx-1"}}
    if previous_create_attempt:
        obj.client.elements.return_value = []
        obj.create_upgrade.side_effect = ERROR("bundle not available")
        with pytest.raises(ERROR, match="bundle not available"):
            orch.sequence([spec], "9.1.0-123", stage="precheck")
        obj.create_upgrade.reset_mock()
    obj.client.elements.return_value = [completed_edge_upgrade()]
    checkpoint = orch._load()

    for stage in ("validate", "precheck", "upgrade", "report"):
        result = orch.sequence([spec], "9.1.0-123", stage=stage)
        assert result["changed"] is False
        assert result["data"]["sequence"][0]["skipped"] is True
        assert "NSX datapath upgrade edge-upgrade-1 already completed" in result["comment"]

    obj.client.elements.assert_called_with(
        "/v1/upgrades", {"domainId": "domain-1", "bundleId": "bundle-1"}
    )
    obj.create_upgrade.assert_not_called()
    obj.start_precheck.assert_not_called()
    assert orch._load() == checkpoint


@pytest.mark.parametrize(
    "scope",
    [
        {},
        {"resourceType": "DOMAIN", "resourceUpgradeSpecs": [{"resourceId": "domain-1"}]},
    ],
)
def test_edge_skip_reads_details_when_history_omits_nsx_options(provider, scope):
    detail = completed_edge_upgrade()
    detail.pop("resourceUpgradeSpecs")
    detail.update(scope)
    provider.client.elements.return_value = [
        {key: detail[key] for key in ("id", "bundleId", "status")}
    ]
    provider.client.get.side_effect = [{"nsxtCluster": {"id": "nsx-1"}}, detail]

    assert (
        provider.inapplicable_reason("NSX_EDGE", "domain-1", "9.1.0-123", bundle_id="bundle-1")
        == "NSX datapath upgrade edge-upgrade-1 already completed for 9.1.0-123"
    )
    provider.client.get.assert_called_with("/v1/upgrades/edge-upgrade-1")


@pytest.mark.parametrize(
    "override",
    [
        {"status": "FAILED"},
        {"bundleId": "other-bundle"},
        {"resourceUpgradeSpecs": [{"type": "DOMAIN", "resourceId": "other-domain"}]},
        {"nsxtUpgradeUserInputSpec": {"nsxtUpgradeOptions": {"isMpUpgrade": True}}},
        {
            "nsxtUpgradeUserInputSpec": {
                "nsxtUpgradeOptions": {"isDatapathApplianceUpgrade": True},
                "nsxtEdgeClusterUpgradeSpecs": [{"edgeClusterId": "selected-edge"}],
            }
        },
    ],
)
def test_unrelated_upgrade_history_does_not_skip_edge_upgrade(provider, override):
    provider.client.get.return_value = {"nsxtCluster": {"id": "nsx-1"}}
    provider.client.elements.return_value = [{**completed_edge_upgrade(), **override}]
    assert (
        provider.inapplicable_reason("NSX_EDGE", "domain-1", "9.1.0-123", bundle_id="bundle-1")
        is None
    )


def test_no_target_uses_latest_depot_bundle(workflow):
    orch, obj = workflow
    obj.inapplicable_reason = Mock(return_value=None)
    obj.latest_bundle = Mock(return_value=bundle(version="9.1.0-456"))
    result = orch.sequence([{"type": "SDDC_MANAGER", "skip_inapplicable": True}], None)
    assert result["changed"] is True
    obj.latest_bundle.assert_called_once_with("SDDC_MANAGER")
    assert obj.find_bundle.call_args.args[:2] == ("SDDC_MANAGER", "9.1.0-456")


def test_no_target_and_no_bundle_skips_component_or_fails(workflow):
    orch, obj = workflow
    obj.latest_bundle = Mock(return_value=None)
    result = orch.sequence([{"type": "HCX", "skip_inapplicable": True}], None)
    assert result["data"]["sequence"][0]["skipped"] is True
    obj.create_upgrade.assert_not_called()
    with pytest.raises(Exception, match="No target configured"):
        orch.sequence(["HCX"], None)


@pytest.mark.parametrize("component", orchestration.COMPONENT_ORDER)
def test_missing_target_bundle_skips_every_sls_stage(workflow, component):
    orch, provider = workflow
    provider.inapplicable_reason = Mock(return_value=None)
    provider.find_bundle.return_value = None
    spec = {"type": component, "skip_inapplicable": True}
    stages = ["validate", "precheck", "upgrade", "report"]
    prepare = Mock()
    if component == "HOST":
        spec.update(options={"cluster_id": "cluster-1"}, host_image={})
        stages.insert(0, "image")

    for stage in stages:
        result = orch.sequence([spec], "9.1.0-123", stage=stage, prepare_host_image=prepare)
        assert result["changed"] is False
        assert "no upgrade bundle in the depot for target 9.1.0-123" in result["comment"]
        assert result["data"]["sequence"][0]["skipped"] is True
    assert orch._load()["components"] == {}
    provider.inapplicable_reason.assert_not_called()
    provider.management_domain_id.assert_not_called()
    prepare.assert_not_called()
    provider.create_upgrade.assert_not_called()


def test_sequence_continues_when_one_target_bundle_is_missing(workflow):
    orch, provider = workflow
    provider.inapplicable_reason = Mock(return_value=None)
    provider.find_bundle.side_effect = lambda component, *_: (
        bundle(component=component) if component == "SDDC_MANAGER" else None
    )
    result = orch.sequence(
        [{"type": component, "skip_inapplicable": True} for component in ("HCX", "SDDC_MANAGER")],
        "9.1.0-123",
    )
    results = {item["component"]: item for item in result["data"]["sequence"]}
    assert results["HCX"]["skipped"] is True
    assert results["SDDC_MANAGER"]["status"] == "COMPLETED"
    provider.create_upgrade.assert_called_once()


def test_missing_bundle_does_not_hide_checkpointed_progress(workflow):
    orch, provider = workflow
    provider.inapplicable_reason = Mock(return_value=None)
    spec = {"type": "SDDC_MANAGER", "skip_inapplicable": True}
    orch.sequence([spec], "9.1.0-123", stage="upgrade")
    provider.find_bundle.return_value = None
    with pytest.raises(ERROR, match="No bundle found for SDDC_MANAGER"):
        orch.sequence([spec], "9.1.0-123", stage="report")


def test_started_component_keeps_its_checkpointed_target(workflow):
    orch, obj = workflow
    obj.inapplicable_reason = Mock(return_value=None)
    obj.latest_bundle = Mock(return_value=bundle(version="9.1.0-123"))
    spec = {"type": "SDDC_MANAGER", "skip_inapplicable": True}
    orch.sequence([spec], None)
    obj.latest_bundle.return_value = bundle(version="9.2.0-999")  # newer build appears later
    assert orch.sequence([dict(spec)], None)["changed"] is False
    obj.create_upgrade.assert_called_once()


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
    assert provider.latest_bundle("SDDC_MANAGER")["id"] == "c"
    assert provider.latest_bundle("HCX")["id"] == "d"
    assert provider.latest_bundle("VCENTER") is None


def _stage(orch, name, stage):
    return orch.sequence([{"type": name}], "9.1.0-123", stage=stage)


def test_host_sls_stages_use_checkpointed_personality(workflow, monkeypatch):
    orch, provider = workflow
    provider.inapplicable_reason = Mock(return_value=None)
    provider.create_upgrade.return_value = {"upgradeId": "upgrade-1", "draftModeUsed": True}
    upload = Mock(return_value="uploaded-personality")
    prepare = Mock(return_value=upload)
    monkeypatch.setattr(execution, "_orch", lambda *args, **kwargs: orch)
    monkeypatch.setattr(execution, "_prepare_host_image", prepare)
    monkeypatch.setattr(execution, "_u", lambda: {"options": {"personality_id": "from-pillar"}})

    def run(stage, **kwargs):
        return execution.run(
            component_type="HOST",
            target_version="9.1.0-123",
            options={"cluster_id": "cluster-1", "personality_id": "old-cluster-personality"},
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
    assert run("image")["changed"] is False
    upload.assert_called_once()
    assert run("validate")["changed"] is False
    run("precheck")
    assert provider.create_upgrade.call_args.kwargs["personality_id"] == "uploaded-personality"
    provider.execute_upgrade.assert_not_called()
    run("upgrade")
    run("report")
    assert run("image")["changed"] is False
    provider.create_upgrade.assert_called_once()


def test_host_state_upgrades_discovered_clusters_in_order(workflow, monkeypatch, tmp_path):
    _, provider = workflow
    provider.client.elements.return_value = [{"id": "c2"}, {"id": "c0"}, {"id": "c1"}]
    provider.inapplicable_reason = Mock(
        side_effect=lambda _, domain, target, cluster, **kw: (
            "already at target" if cluster == "c0" else None
        )
    )
    provider.create_upgrade.return_value = {"upgradeId": "upgrade-1", "draftModeUsed": True}
    prepare = Mock(
        side_effect=lambda _, profile, spec, bundle, name: Mock(
            return_value=f"personality-{spec['options']['cluster_id']}"
        )
    )
    monkeypatch.setattr(execution, "_provider", Mock(return_value=provider))
    monkeypatch.setattr(execution, "_prepare_host_image", prepare)
    monkeypatch.setattr(execution, "_u", lambda: {"checkpoint_file": str(tmp_path / "upgrade")})
    monkeypatch.setattr(
        states,
        "__salt__",
        {"vcf_upgrade.run_host_clusters": execution.run_host_clusters},
        raising=False,
    )
    monkeypatch.setattr(states, "__opts__", {"test": True}, raising=False)
    args = {"domain_id": "workload", "target_version": "9.1.0-123", "profile": "site"}
    preview = states.host_clusters_upgraded("hosts", **args)
    assert preview["result"] is None
    provider.create_upgrade.assert_not_called()
    assert not list(tmp_path.iterdir())

    states.__opts__["test"] = False
    prepare.reset_mock()
    result = states.host_clusters_upgraded("hosts", **args)
    assert result["result"] is True
    assert [cluster["clusterId"] for cluster in result["changes"]["clusters"]] == ["c0", "c1", "c2"]
    assert "Skipped c0 (already at target)" in result["comment"]
    assert [
        (call.kwargs["cluster_id"], call.kwargs["personality_id"])
        for call in provider.create_upgrade.call_args_list
    ] == [("c1", "personality-c1"), ("c2", "personality-c2")]
    assert (tmp_path / "upgrade.host.c1").is_file()
    assert (tmp_path / "upgrade.host.c2").is_file()
    assert not (tmp_path / "upgrade.host.c0").exists()
    provider.client.elements.assert_called_with("/v1/clusters", {"domainId": "workload"})
    provider.management_domain_id.assert_not_called()
    assert states.host_clusters_upgraded("hosts", **args)["changes"] == {}
    assert prepare.call_count == 2
    assert provider.create_upgrade.call_count == 2


def test_host_state_skips_empty_management_domain(provider, monkeypatch):
    provider.management_domain_id = Mock(return_value="management")
    provider.client.elements.return_value = []
    monkeypatch.setattr(execution, "_provider", Mock(return_value=provider))
    monkeypatch.setattr(execution, "_u", lambda: {})
    result = execution.run_host_clusters()
    assert result["changed"] is False
    assert result["data"]["clusters"] == []
    provider.client.elements.assert_called_once_with("/v1/clusters", {"domainId": "management"})


def test_host_image_failure_blocks_precheck_and_repeat_submission(workflow):
    orch, provider = workflow
    spec = {
        "type": "HOST",
        "options": {"cluster_id": "cluster-1"},
        "host_image": {"esx_version": "9.1.0-0.0.456"},
        "skip_inapplicable": True,
    }
    provider.inapplicable_reason = Mock(return_value="already at target")
    upload = Mock(side_effect=ERROR("upload outcome unknown"))
    prepare = Mock(return_value=upload)

    def import_image():
        return orch.sequence([spec], "9.1.0-123", stage="image", prepare_host_image=prepare)

    assert import_image()["changed"] is False
    prepare.assert_not_called()

    provider.inapplicable_reason.return_value = None
    with pytest.raises(ERROR, match="upload outcome unknown"):
        import_image()
    with pytest.raises(ERROR, match="image submission outcome is unknown"):
        import_image()
    with pytest.raises(ERROR, match="run the host image import step first"):
        orch.sequence([spec], "9.1.0-123", stage="precheck")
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
                    "vcenter": {"host": "vc.test", "username": "vc-user", "password": "secret"}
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
        {"host_image": {"esx_version": requested}, "options": {"cluster_id": "cluster-1"}},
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
        (["9.1.0-0.10.456", "9.1.0-0.20.456"], "matches: 9.1.0-0.10.456, 9.1.0-0.20.456"),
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
    assert _stage(orch, "VCENTER", "precheck")["data"]["sequence"][0]["skipped"] is True

    with pytest.raises(Exception, match="not upgraded yet"):
        _stage(orch, "VCENTER", "report")
    up = _stage(orch, "VCENTER", "upgrade")
    assert up["data"]["sequence"][0]["status"] == "UPGRADE_COMPLETED"
    obj.execute_upgrade.assert_called_once()
    obj.validate_post_upgrade.assert_not_called()

    rep = _stage(orch, "VCENTER", "report")
    assert rep["data"]["sequence"][0]["status"] == "COMPLETED"
    obj.validate_post_upgrade.assert_called_once()
    obj.create_upgrade.assert_called_once()
    assert _stage(orch, "VCENTER", "report")["changed"] is False


def test_vcenter_report_reuses_checkpoint_domain_when_discovery_is_unreachable(workflow):
    orch, obj = workflow
    assert (
        _stage(orch, "VCENTER", "upgrade")["data"]["sequence"][0]["status"] == "UPGRADE_COMPLETED"
    )
    obj.management_domain_id.reset_mock()
    obj.management_domain_id.side_effect = orchestration.SddcConnectionError(
        "SDDC Manager API GET /v1/domains connection failed"
    )

    with pytest.raises(
        ERROR, match="Checkpoint belongs to a different endpoint, target or sequence"
    ):
        orch.sequence(["VCENTER"], "9.1.0-123", domain_id="another-domain", stage="report")

    result = _stage(orch, "VCENTER", "report")
    assert result["data"]["sequence"][0]["status"] == "COMPLETED"
    obj.management_domain_id.assert_not_called()
    obj.validate_post_upgrade.assert_called_once_with(
        "domain-1",
        "VCENTER",
        "9.1.0-123",
        bundle_id="bundle-1",
        cluster_id=None,
        check_version=True,
    )
    obj.create_upgrade.assert_called_once()


def test_sddc_manager_precheck_step_never_creates_the_upgrade(workflow):
    orch, obj = workflow
    pre = _stage(orch, "SDDC_MANAGER", "precheck")
    assert pre["data"]["sequence"][0]["status"] == "PRECHECK_COMPLETED"
    obj.create_upgrade.assert_not_called()
    _stage(orch, "SDDC_MANAGER", "upgrade")
    obj.create_upgrade.assert_called_once()
    obj.start_precheck.assert_called_once()  # the upgrade step does not repeat the precheck
    assert _stage(orch, "SDDC_MANAGER", "report")["data"]["sequence"][0]["status"] == "COMPLETED"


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


def test_without_skip_flag_applicability_is_not_checked(workflow):
    orch, obj = workflow
    obj.inapplicable_reason = Mock(return_value="never used")
    orch.sequence(["SDDC_MANAGER"], "9.1.0-123")
    obj.inapplicable_reason.assert_not_called()


def test_inapplicable_reason_covers_absent_and_current(provider):
    def with_domain(**domain):
        provider.client.get = Mock(return_value=domain)
        provider.find_bundle = Mock(return_value=bundle())
        provider.validate_post_upgrade = Mock(return_value={"healthy": False})

    with_domain()
    assert "NSX" in provider.inapplicable_reason("NSX_EDGE", "d", "9.1.0-123")
    assert "vCenter" in provider.inapplicable_reason("VCENTER", "d", "9.1.0-123")
    assert "HCX is not deployed" in provider.inapplicable_reason("HCX", "d", "9.1.0-123")
    with_domain(vcenters=[{"id": "vc"}], hcxManagers=[{"id": "hcx-1"}])
    assert provider.inapplicable_reason("VCENTER", "d", "9.1.0-123") is None
    provider.validate_post_upgrade.return_value = {"healthy": True, "expectedVersion": "9.1.0"}
    assert "already at 9.1.0" in provider.inapplicable_reason("VCENTER", "d", "9.1.0-123")
    provider.find_bundle.return_value = None
    assert provider.inapplicable_reason("HCX", "d", "9.1.0-123") is None
    assert provider.inapplicable_reason("VCENTER", "d", "9.1.0-123") is None


def test_sequence_runs_in_fixed_component_order(workflow):
    orch, _obj = workflow
    host = {"type": "HOST", "options": {"cluster_id": "c1", "personality_id": "p1"}}
    expanded = orch._expand([host, "VCENTER", "NSX_T_MANAGER", "SDDC_MANAGER"], "9.1.0-123", None)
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
                "clusters": [
                    {"cluster_id": "c2", "personality_id": "p"},
                    {"cluster_id": "c1", "personality_id": "p"},
                ],
            },
            "SDDC_MANAGER",
        ],
        "9.1.0-123",
        None,
    )
    assert [spec["name"] for spec in expanded] == ["SDDC_MANAGER", "HOST:c2", "HOST:c1"]


def test_failed_precheck_never_executes_or_recreates(workflow):
    orch, obj = workflow
    obj.create_upgrade.return_value["draftModeUsed"] = True
    obj.wait_precheck.side_effect = ERROR("precheck failed")
    for _ in range(2):
        with pytest.raises(ERROR, match="precheck failed"):
            orch.full_upgrade("NSX_T_MANAGER", "9.1.0-123")
    obj.execute_upgrade.assert_not_called()
    obj.create_upgrade.assert_called_once()
    obj.start_precheck.assert_called_once()


@pytest.mark.parametrize("legacy_checkpoint", [False, True])
def test_failed_draft_precheck_rerun_starts_fresh_on_same_upgrade(workflow, legacy_checkpoint):
    orch, obj = workflow
    obj.create_upgrade.return_value["draftModeUsed"] = True
    failure = {
        "status": "COMPLETED_WITH_SUCCESS",
        "failed": True,
        "issues": [{"validationName": "NSX-T Backup Configuration"}] * 2,
    }
    obj.start_precheck.side_effect = [{"checkSetId": "run-1"}, {"checkSetId": "run-2"}]
    obj.wait_precheck.side_effect = (
        [ERROR("VCF precheck run-1 failed")] if legacy_checkpoint else [failure]
    )
    with pytest.raises(ERROR, match="VCF precheck run-1 failed") as error:
        _stage(orch, "NSX_T_MANAGER", "precheck")
    checkpoint = orch._load()["components"]["NSX_T_MANAGER"]
    assert checkpoint["phase"] == ("PRECHECK_RUNNING" if legacy_checkpoint else "PRECHECK_FAILED")
    assert checkpoint["checkSetId"] == ("run-1" if legacy_checkpoint else None)
    if not legacy_checkpoint:
        assert str(error.value).endswith(": NSX-T Backup Configuration (severity=ERROR)")

    success = {"status": "COMPLETED_WITH_SUCCESS", "failed": False}
    obj.wait_precheck.reset_mock()
    obj.wait_precheck.side_effect = [failure, success] if legacy_checkpoint else [success]
    result = _stage(orch, "NSX_T_MANAGER", "precheck")
    assert result["data"]["sequence"][0]["status"] == "PRECHECK_COMPLETED"
    assert [call.args[0] for call in obj.wait_precheck.call_args_list] == (
        ["run-1", "run-2"] if legacy_checkpoint else ["run-2"]
    )
    assert obj.start_precheck.call_count == 2
    assert obj.start_precheck.call_args.args[0] == "upgrade-1"
    obj.create_upgrade.assert_called_once()
    obj.execute_upgrade.assert_not_called()


def test_partial_draft_precheck_failure_keeps_running_check_set(workflow):
    orch, obj = workflow
    obj.create_upgrade.return_value["draftModeUsed"] = True
    obj.wait_precheck.return_value = {"status": "IN_PROGRESS", "failed": True}
    for _ in range(2):
        with pytest.raises(ERROR, match="VCF precheck run-1 failed"):
            _stage(orch, "NSX_T_MANAGER", "precheck")

    checkpoint = orch._load()["components"]["NSX_T_MANAGER"]
    assert checkpoint["checkSetId"] == "run-1"
    assert checkpoint["phase"] == "PRECHECK_RUNNING"
    obj.start_precheck.assert_called_once()
    obj.execute_upgrade.assert_not_called()


def test_all_sequence_specs_validated_before_creation(workflow):
    orch, obj = workflow
    with pytest.raises(ERROR, match="HOST requires"):
        orch.sequence(["SDDC_MANAGER", "HOST"], "9.1.0-123")
    obj.create_upgrade.assert_not_called()


def test_host_expansion_discards_display_name_and_keeps_cluster_identity(workflow):
    orch, _obj = workflow
    result = orch._expand(
        [
            {
                "type": "HOST",
                "clusters": [{"name": "friendly", "cluster_id": "c-1", "personality_id": "p-1"}],
            }
        ],
        "9.1.0-123",
        "domain-1",
    )
    assert result[0]["name"] == "HOST:c-1"
    assert "name" not in result[0]["options"]


def test_dry_run_does_not_write_checkpoint_or_submit(workflow):
    orch, obj = workflow
    assert orch.full_upgrade("SDDC_MANAGER", "9.1.0-123", dry_run=True)["changed"]
    assert not __import__("pathlib").Path(orch.checkpoint_file).exists()
    obj.create_upgrade.assert_not_called()


def test_checkpoint_lock_prevents_concurrent_mutation(workflow):
    orch, obj = workflow
    other = orchestration.VcfUpgradeOrchestrator(obj, checkpoint_file=orch.checkpoint_file)
    with orch._lock():
        with pytest.raises(ERROR, match="Another upgrade"):
            other.full_upgrade("SDDC_MANAGER", "9.1.0-123")
    obj.create_upgrade.assert_not_called()


def test_checkpoint_lock_uses_msvcrt_where_fcntl_is_missing(workflow, monkeypatch):
    orch, _obj = workflow
    calls = []

    def locking(_fd, mode, _nbytes):
        calls.append(mode)
        if mode == "lock-held":
            raise OSError("locked")

    fake = Mock(LK_NBLCK="nonblocking", LK_UNLCK="unlock", locking=locking)
    monkeypatch.setattr(orchestration, "fcntl", None)
    monkeypatch.setattr(orchestration, "msvcrt", fake, raising=False)
    with orch._lock():
        assert calls == ["nonblocking"]
    assert calls == ["nonblocking", "unlock"]

    fake.LK_NBLCK = "lock-held"
    with pytest.raises(ERROR, match="Another upgrade"):
        with orch._lock():
            pass


def test_state_test_mode_reports_none_and_does_not_monitor(monkeypatch):
    called = Mock(return_value={"changed": True, "comment": "would change", "data": {"id": "plan"}})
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
    monkeypatch.setattr(execution, "_u", lambda: {"target_build": "9.1.0-123"})
    assert execution.run()["changed"] is True
    obj.create_upgrade.assert_called_once()


class SimulatedSddc:
    """Exercise the real transport/provider/orchestrator together without network calls."""

    def __init__(self):
        self.upgrades = {}
        self.prechecked = set()
        self.calls = []
        self.components = ["SDDC_MANAGER", "NSX_T_MANAGER", "VCENTER", "HOST"]

    def request(self, method, url, **kwargs):  # pylint: disable=too-many-return-statements
        from urllib.parse import urlsplit

        path = urlsplit(url).path
        body = kwargs.get("json")
        self.calls.append((method, path, deepcopy(body)))
        if path == "/v1/tokens":
            return response(data={"accessToken": "test-token"})
        assert kwargs["headers"]["Authorization"] == "Bearer test-token"
        if method == "GET":
            if path == "/v1/domains":
                return response(data={"elements": [{"id": "domain-1", "type": "MANAGEMENT"}]})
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
                return response(
                    data={"elements": [bundle(component=c, bid=c) for c in self.components]}
                )
            if path.startswith("/v1/bundles/"):
                ctype = path.rsplit("/", 1)[-1]
                detail = bundle(component=ctype, bid=ctype)
                if ctype == "SDDC_MANAGER":
                    detail["components"][0]["toVersion"] = "9.1.0.0.456"
                return response(data=detail)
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
                    data={"esxiVersion": "9.1.0-0.0.456", "configurationStatus": "ACTIVE"}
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
                                "fqdn": "sddc.example.test",
                                "version": "9.1.0.0-456",
                            }
                        ]
                    }
                )
            if path.startswith("/v1/upgrades/"):
                return response(data=self.upgrades[path.rsplit("/", 1)[-1]])
            if path.startswith("/v1/system/check-sets/run-"):
                return response(data={"status": "COMPLETED", "validationResult": {}})
        if method == "POST":
            if path == "/v1/upgrades":
                uid = "upgrade-" + str(len(self.upgrades))
                self.upgrades[uid] = {
                    "id": uid,
                    "status": "DRAFT" if body["draftMode"] else "COMPLETED_WITH_SUCCESS",
                }
                return response(
                    202, {"id": uid, "resources": [{"type": "UPGRADE_ID", "resourceId": uid}]}
                )
            if path == "/v1/system/check-sets/queries":
                resource = body["domains"][0]["resources"][0]
                if resource["resourceType"] == "SDDC_MANAGER":
                    assert resource["resourceTargetVersion"] == "9.1.0.0.456"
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
                                    "resourceName": "sddc.example.test",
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
                                "resourceId": "resource-1",
                                "resourceName": "test",
                                "resourceType": "HOST",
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
                    assert body["metadata"] == {"targetVersion": "9.1.0.0"}
                    assert body["resources"] == [
                        {
                            "resourceId": "sddc.example.test",
                            "resourceType": "SDDC_MANAGER",
                            "resourceName": "sddc.example.test",
                            "domain": {
                                "domainId": "domain-1",
                                "domainName": "mgmt",
                                "domainType": "MANAGEMENT",
                            },
                            "checkSets": [{}],
                        }
                    ]
                return response(202, {"id": "run-1"})
        if method == "PATCH" and path.startswith("/v1/upgrades/"):
            uid = path.rsplit("/", 1)[-1]
            assert uid in self.prechecked, "Draft execution must follow prechecks"
            self.upgrades[uid]["status"] = "COMPLETED_WITH_SUCCESS"
            return response(data=self.upgrades[uid])
        raise AssertionError(f"Unexpected API request: {method} {path}")


def test_real_transport_whole_sequence_and_idempotent_rerun(tmp_path):
    server = SimulatedSddc()
    obj = api.VcfUpgradeProvider("manager.test", "u", "p")
    obj.client.session.request = server.request
    orch = orchestration.VcfUpgradeOrchestrator(
        obj, checkpoint_file=str(tmp_path / "checkpoint.json")
    )
    sequence = [
        "SDDC_MANAGER",
        "NSX_T_MANAGER",
        "VCENTER",
        {
            "type": "HOST",
            "clusters": [
                {"name": "management", "cluster_id": "cluster-1", "personality_id": "image-1"}
            ],
        },
    ]
    assert orch.sequence(sequence, "9.1.0-123")["changed"] is True
    assert len(server.upgrades) == 4
    assert len(server.prechecked) == 3
    assert orch.sequence(sequence, "9.1.0-123")["changed"] is False
    assert (
        sum(method == "POST" and path == "/v1/upgrades" for method, path, body in server.calls) == 4
    )
    checkpoint = json.loads((tmp_path / "checkpoint.json").read_text())
    assert all(c["phase"] == "COMPLETED" for c in checkpoint["components"].values())
    assert "password" not in (tmp_path / "checkpoint.json").read_text()


def test_inventory_version_layouts():
    assert api._version_match("9.1.0.0-456", "9.1.0-0.0.456")
    assert api._version_match("9.1.0-456", "9.1.0.0.456")
    assert not api._version_match("9.1.0-456", "9.1.0.0.999")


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


def test_incomplete_reset_rejected(workflow):
    orch, obj = workflow
    obj.wait_upgrade.side_effect = ERROR("monitor interrupted")
    with pytest.raises(ERROR):
        orch.full_upgrade("SDDC_MANAGER", "9.1.0-123")
    with pytest.raises(ERROR, match="Cannot reset"):
        orch.sequence(["SDDC_MANAGER"], "9.1.0-123", reset_checkpoint=True)
    obj.create_upgrade.assert_called_once()


def test_resource_without_id_never_triggers_run(provider):
    provider.client.get.side_effect = [
        bundle(component="VCENTER"),
        {"vcenters": [{"fqdn": "vc.test"}]},
    ]
    provider.client.post.return_value = {"queryId": "q", "resources": [{"checkSets": []}]}
    with pytest.raises(ERROR, match="without an id"):
        provider.start_precheck("u-1", "domain-1", "bundle-1", "VCENTER")
    assert provider.client.post.call_count == 1


def test_empty_check_sets_trigger_run_without_selection(provider):
    provider.client.get.side_effect = [
        bundle(component="NSX_T_MANAGER"),
        {"nsxtCluster": {"vipFqdn": "nsx.test"}},
    ]
    provider.client.post.side_effect = [
        {
            "queryId": "q",
            "resources": [
                {"resourceId": "nsx-1", "resourceType": "NSX_T_MANAGER", "resourceName": "nsx.test"}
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
                "sddc_manager": {"host": "default.test", "username": "u", "password": "p"},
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
                "vcf_upgrade": {"target_build": "9.1.0-123"},
            }
        },
        "cachedir": "/tmp/salt-cache",
    }
    monkeypatch.setattr(execution, "__opts__", opts, raising=False)
    assert execution._provider().client.base_url == "https://default.test:443"
    assert execution._provider(profile="other").client.base_url == "https://other.test:8443"
    assert execution._u()["target_build"] == "9.1.0-123"
    assert execution._orch().checkpoint_file == "/tmp/salt-cache/vcf-upgrade.json"


def test_native_port_does_not_import_standalone_package():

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


def test_unknown_precheck_submission_is_not_retriggered(workflow):
    orch, obj = workflow
    obj.create_upgrade.return_value["draftModeUsed"] = True
    obj.start_precheck.side_effect = transport.SddcConnectionError("lost response")
    with pytest.raises(ERROR):
        orch.full_upgrade("VCENTER", "9.1.0-123")
    with pytest.raises(ERROR, match="outcome is unknown"):
        orch.full_upgrade("VCENTER", "9.1.0-123")
    obj.create_upgrade.assert_called_once()
    obj.start_precheck.assert_called_once()
    obj.execute_upgrade.assert_not_called()


def test_postcondition_failure_resumes_without_new_upgrade(workflow):
    orch, obj = workflow
    obj.validate_post_upgrade.return_value = {"healthy": False}
    with pytest.raises(ERROR, match="inventory validation"):
        orch.full_upgrade("SDDC_MANAGER", "9.1.0-123")
    obj.validate_post_upgrade.return_value = {"healthy": True}
    orch.full_upgrade("SDDC_MANAGER", "9.1.0-123")
    obj.create_upgrade.assert_called_once()


def test_duplicate_component_names_fail_before_submission(workflow):
    orch, obj = workflow
    with pytest.raises(ERROR, match="unique"):
        orch.sequence(["VCENTER", "VCENTER"], "9.1.0-123")
    obj.create_upgrade.assert_not_called()


def test_invalid_sequence_option_rejected_before_any_submission(workflow):
    orch, obj = workflow
    with pytest.raises(ERROR, match="Unsupported upgrade options"):
        orch.sequence(
            ["SDDC_MANAGER", {"type": "VCENTER", "options": {"misspelled_option": True}}],
            "9.1.0-123",
        )
    obj.create_upgrade.assert_not_called()


def test_profile_typo_rejected_before_connecting():
    with pytest.raises(ERROR, match="Unknown SDDC Manager profile"):
        api.get_provider(
            {
                "pillar": {
                    "saltext.vcf": {
                        "sddc_manager": {"host": "default.test", "username": "u", "password": "p"}
                    }
                }
            },
            profile="typo",
        )


def test_nullable_checkpoint_uses_salt_cachedir(monkeypatch):
    monkeypatch.setattr(execution, "__opts__", {"cachedir": "/tmp/salt-test"}, raising=False)
    monkeypatch.setattr(execution, "_u", lambda: {"checkpoint_file": None})
    monkeypatch.setattr(execution, "_provider", lambda **kw: Mock())
    assert execution._orch().checkpoint_file == "/tmp/salt-test/vcf-upgrade.json"


def test_completed_dry_run_is_unchanged_and_does_not_write(workflow):

    orch, obj = workflow
    orch.full_upgrade("SDDC_MANAGER", "9.1.0-123")
    before = Path(orch.checkpoint_file).read_bytes()
    assert not orch.full_upgrade("SDDC_MANAGER", "9.1.0-123", dry_run=True)["changed"]
    assert Path(orch.checkpoint_file).read_bytes() == before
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
        {"syncStatus": "SYNC_FAILED", "errorMessage": "Vmware compatibility data download failed."},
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


def test_sequence_syncs_depot_before_the_bundle_lookup(workflow):
    orch, obj = workflow
    order = Mock()
    obj.sync_depot = order.sync
    obj.find_bundle = order.find
    order.find.return_value = bundle()
    orch.sequence(["SDDC_MANAGER"], "9.1.0-123", sync_depot=True)
    names = [call[0] for call in order.mock_calls]
    assert names.index("sync") < names.index("find")


def test_sequence_does_not_sync_in_dry_run_or_when_disabled(workflow):
    orch, obj = workflow
    obj.sync_depot = Mock()
    orch.sequence(["SDDC_MANAGER"], "9.1.0-123", dry_run=True, sync_depot=True)
    orch.sequence(["SDDC_MANAGER"], "9.1.0-123", sync_depot=False)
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


def test_default_checkpoint_name_uses_host_component_and_target(monkeypatch):
    opts = {"cachedir": "/cache", "pillar": {}}
    monkeypatch.setattr(execution, "__opts__", opts, raising=False)
    provider = Mock()
    provider.client.base_url = "https://sddc.example.test:8243"
    monkeypatch.setattr(execution, "_provider", lambda **kw: provider)
    orch = execution._orch(None, "VCENTER", "9.1.2-12345678")
    assert orch.checkpoint_file == "/cache/sddc.example.test-VCENTER-9.1.2-12345678.json"
    # An explicit file, or one from the pillar, still wins.
    assert execution._orch("/x.json", "VCENTER", "1").checkpoint_file == "/x.json"
    opts["pillar"] = {"saltext.vcf": {"vcf_upgrade": {"checkpoint_file": "/p.json"}}}
    assert execution._orch(None, "VCENTER", "1").checkpoint_file == "/p.json"
    # Calls with no component/target keep the legacy shared name.
    opts["pillar"] = {}
    assert execution._orch().checkpoint_file == "/cache/vcf-upgrade.json"


def test_depot_target_checkpoint_is_reused_between_stages(monkeypatch, tmp_path, workflow):
    _, provider = workflow
    provider.latest_bundle = Mock(return_value=bundle())
    monkeypatch.setattr(execution, "__opts__", {"cachedir": str(tmp_path)}, raising=False)
    monkeypatch.setattr(execution, "_u", dict)
    monkeypatch.setattr(execution, "_provider", lambda **kwargs: provider)
    expected = tmp_path / "manager.test-SDDC_MANAGER-9.1.0-123.json"

    result = execution.run(stage="precheck")
    assert Path(result["data"]["checkpointFile"]) == expected
    assert expected.is_file()

    provider.latest_bundle.return_value = bundle(version="9.1.0-456")
    assert Path(execution.run(stage="upgrade")["data"]["checkpointFile"]) == expected
    assert Path(execution.run(stage="report")["data"]["checkpointFile"]) == expected
    provider.latest_bundle.assert_called_once_with("SDDC_MANAGER")
    provider.create_upgrade.assert_called_once()
    assert sorted(tmp_path.glob("*.json")) == [expected]


def test_run_sequence_checkpoint_uses_depot_target(monkeypatch, tmp_path, workflow):
    _, provider = workflow
    provider.latest_bundle = Mock(side_effect=[bundle(), None])
    sequence = ["SDDC_MANAGER", {"type": "HCX", "skip_inapplicable": True}]
    monkeypatch.setattr(execution, "__opts__", {"cachedir": str(tmp_path)}, raising=False)
    monkeypatch.setattr(execution, "_u", lambda: {"sequence": sequence})
    monkeypatch.setattr(execution, "_provider", lambda **kwargs: provider)

    expected = tmp_path / "manager.test-SDDC_MANAGER_HCX-9.1.0-123.json"
    assert Path(execution.run_sequence()["data"]["checkpointFile"]) == expected
    assert Path(execution.run_sequence()["data"]["checkpointFile"]) == expected
    assert provider.latest_bundle.call_count == 2
    assert sorted(tmp_path.glob("*.json")) == [expected]
