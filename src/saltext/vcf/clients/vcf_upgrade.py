"""SDDC Manager upgrade API payloads, discovery, prechecks and monitoring."""

import ipaddress
import logging
import re
import time
from datetime import datetime
from datetime import timezone
from urllib.parse import urlsplit

from saltext.vcf.clients import vcf_upgrade_api
from saltext.vcf.clients.vcf_upgrade_applicability import assess
from saltext.vcf.utils.vcf_upgrade_transport import TRANSIENT_HTTP
from saltext.vcf.utils.vcf_upgrade_transport import CommandExecutionError
from saltext.vcf.utils.vcf_upgrade_transport import SddcConnectionError
from saltext.vcf.utils.vcf_upgrade_transport import SddcHttpError
from saltext.vcf.utils.vcf_upgrade_transport import SddcManagerClient
from saltext.vcf.utils.vcf_upgrade_transport import boolean
from saltext.vcf.utils.vcf_upgrade_transport import poll_settings

DEPOT_SYNC_PATH = "/v1/system/settings/depot/depot-sync-info"
CONFIG_DRIFTS_PATH = "/v1/config-drifts"
CONFIG_RECONCILIATIONS_PATH = "/v1/config-drift-reconciliations"
ACTIVE_DEPOT_SYNC = {"SYNC_IN_PROGRESS", "RUNNING", "PENDING", "STARTED", "SYNCING"}
UNSUPPORTED_CATALOG_HTTP = {404, 501}
TRANSIENT_RELEASE_SAVE_HTTP = {408, 500, 502, 503, 504}

SUCCESS_UPGRADE = {"COMPLETED_WITH_SUCCESS", "SUCCESSFUL", "SUCCESS", "NOT_NEEDED"}
ACTIVE_UPGRADE = {"INPROGRESS", "IN_PROGRESS", "SCHEDULED", "QUEUED", "CANCELLING"}
FAIL_UPGRADE = {
    "FAILED",
    "COMPLETED_WITH_FAILURE",
    "CANCELLED",
    "ERROR",
    "COMPLETED_WITH_WARNING",
    "COMPLETED_WITH_ERRORS",
    "SKIPPED",
    "TIMEDOUT",
    "COMPLETED_WITH_INVALID_DATA",
}
BUNDLE_TERMINAL = {"SUCCESSFUL", "FAILED", "CANCELLED"}
ACTIVE_BUNDLE_DOWNLOAD = {"IN_PROGRESS", "SCHEDULED"}
DRAFT_CREATION_IN_PROGRESS = {"PENDING", "IN_PROGRESS", "INPROGRESS", "QUEUED"}
ACTIVE_PERSONALITY_UPLOAD = {"IN_PROGRESS", "PENDING", "QUEUED"}
SUCCESS_PRECHECK = SUCCESS_UPGRADE | {"COMPLETED"}
FAIL_PRECHECK = FAIL_UPGRADE | {"TIMED_OUT"}
HEALTHY_NSX_CLUSTER = {"ACTIVE", "STABLE"}
REPLACEABLE_UPGRADE_FAILURES = {
    "FAILED",
    "COMPLETED_WITH_FAILURE",
    "COMPLETED_WITH_INVALID_DATA",
    "TIMEDOUT",
    "ERROR",
}


COMPONENTS = {"SDDC_MANAGER", "HCX", "NSX_T_MANAGER", "NSX_EDGE", "VCENTER", "HOST"}
# NSX_EDGE is a sequence/user-facing component; SDDC Manager upgrades it through the NSX bundle.
API_COMPONENT = {"NSX_EDGE": "NSX_T_MANAGER"}
# (component, requested image type, depot bundle type) eligible for UNKNOWN verification.
UNKNOWN_IMAGE_CATALOG_FALLBACKS = {("SDDC_MANAGER", "PATCH", "SDDC_MANAGER")}


def _version(value):
    text = str(value or "").split(" ", 1)[0]
    match = re.fullmatch(r"(\d+(?:\.\d+)*)(?:-(\d+(?:\.\d+)*))?", text)
    if not match:
        raise CommandExecutionError(f"Invalid version: {value!r}")
    parts = tuple(int(x) for x in match[1].split("."))
    if len(parts) > 5 or (len(parts) == 5 and match[2]):
        raise CommandExecutionError("Unsupported version layout")
    build = str(parts[4]) if len(parts) == 5 else match[2]
    if build and "." in build:
        # vLCM image notation is release-0.0.build.
        prefix, _, build = build.rpartition(".")
        if prefix != "0.0":
            raise CommandExecutionError("Unsupported image build layout")
    return tuple((list(parts[:4]) + [0] * 4)[:4]), build


def validate_target_version(value):
    if value == "latest":
        return value
    if not isinstance(value, str) or not value.strip() or _version(value)[1] is None:
        raise CommandExecutionError("An exact target build or 'latest' is required")
    return value


def validate_target_release(value):
    """A domain target is a VCF release, never a component build or ``latest``."""
    if not isinstance(value, str) or not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", value):
        raise CommandExecutionError("An explicit target_release such as 9.0.0.0 is required")
    return value


def validate_schedule(schedule, timestamp, *, required=False, future=False):
    if schedule is None:
        if required or timestamp is not None:
            raise CommandExecutionError("Set schedule_for_later explicitly to approve execution")
        return None
    schedule = boolean(schedule, "schedule_for_later")
    if not schedule:
        if timestamp is not None:
            raise CommandExecutionError("scheduled_timestamp requires schedule_for_later=true")
        return False
    try:
        when = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError) as exc:
        raise CommandExecutionError(
            "scheduled_timestamp must be an ISO 8601 timestamp with timezone"
        ) from exc
    if when.utcoffset() is None:
        raise CommandExecutionError("scheduled_timestamp must include a timezone")
    if future and when <= datetime.now(timezone.utc):
        raise CommandExecutionError("scheduled_timestamp must be in the future")
    return True


def _triplet(value):
    return _version(value)[0][:3]


def _version_match(target, bundle_version):
    if not target:
        return True
    target_parts, target_build_number = _version(target)
    bundle_parts, bundle_build = _version(bundle_version)
    return target_parts == bundle_parts and (
        target_build_number is None or target_build_number == bundle_build
    )


def _component(value):
    if not value:
        raise CommandExecutionError("An explicit component_type is required")
    value = str(value).upper()
    if value not in COMPONENTS:
        raise CommandExecutionError(f"Unsupported component_type: {value}")
    return value


def _api_component(value):
    value = _component(value)
    return API_COMPONENT.get(value, value)


def _matching_components(bundle, component_type, image_type):
    """Match both fields on the same depot component."""
    if not isinstance(image_type, str) or not image_type.strip():
        raise CommandExecutionError("A nonempty image_type is required")
    return [
        component
        for component in bundle.get("components", [])
        if (component.get("type") or component.get("softwareType")) == component_type
        and component.get("imageType") == image_type
    ]


def bundle_target_version(bundle):
    """Return the execution target without changing the depot's bundle version."""
    return bundle.get("_sddc_patch_target_version", bundle.get("version"))


def _id(value, name):
    if not value or not re.fullmatch(r"[A-Za-z0-9_.:-]+", str(value)):
        raise CommandExecutionError(f"A valid {name} is required")
    return str(value)


def _precheck_issue_summary(issues):
    """Describe named findings using the severity and importance reported by SDDC Manager."""
    findings = []
    for issue in issues or []:
        name = issue.get("validationName")
        if not name:
            continue
        severity = str(issue.get("severity") or "ERROR").upper()
        importance = issue.get("importanceLevel")
        label = f"severity={severity}"
        if importance:
            label += f", importance={importance}"
        finding = f"{name} ({label})"
        if finding not in findings:
            findings.append(finding)
    return "; ".join(findings) if findings else "inspect get_precheck_status"


class VcfUpgradeProvider:
    def __init__(
        self,
        host,
        username,
        password,
        protocol="https",
        port=443,
        verify_ssl=True,
        timeout=60,
        logger=None,
    ):
        self.log = logger or logging.getLogger(__name__)
        self.client = SddcManagerClient(
            host, username, password, protocol, port, verify_ssl, timeout, self.log
        )

    def list_target_versions(
        self,
        component_type,
        domain_id=None,
        current_version=None,
        min_bump="ANY",
        *,
        domain_name=None,
    ):
        component_type = _api_component(component_type)
        if min_bump not in {"MAJOR_OR_MINOR", "ANY"}:
            raise CommandExecutionError("min_bump must be MAJOR_OR_MINOR or ANY")
        if domain_id is None and domain_name is None:
            domain_id = self.management_domain_id()
        else:
            domain_id = self.resolve_domain_id(domain_id, domain_name)
        current = current_version or self.current_domain_version(domain_id)
        releases = self.client.elements("/v1/releases", params={"includeOnlyCompatible": "true"})
        cur = tuple(
            int(x) if str(x).isdigit() else 0
            for x in (str(current).split("-", maxsplit=1)[0].split(".") + ["0"] * 4)[:4]
        )
        out = set()
        for r in releases:
            v = r.get("version")
            if not v or not any(c.get("name") == component_type for c in r.get("bom", [])):
                continue
            vt = tuple(
                int(x) if str(x).isdigit() else 0
                for x in (str(v).split("-", maxsplit=1)[0].split(".") + ["0"] * 4)[:4]
            )
            if vt <= cur:
                continue
            if min_bump == "MAJOR_OR_MINOR" and vt[:2] == cur[:2]:
                continue
            out.add(v)
        return sorted(
            out,
            key=lambda v: tuple(
                int(x) if x.isdigit() else 0 for x in (v.split("-")[0].split(".") + ["0"] * 4)[:4]
            ),
            reverse=True,
        )

    def list_bundle_builds(self, release_version, component_type, image_type):
        component_type = _api_component(component_type)
        bundles = self.client.elements("/v1/bundles")
        matches = {}
        for bundle in self._upgrade_bundles(
            bundles, component_type, image_type, target_version=release_version
        ):
            version = bundle_target_version(bundle)
            if _version_match(release_version, version):
                matches[version] = bundle

        def build(v):
            m = re.search(r"-(\d+)", str(v))
            return int(m.group(1)) if m else 0

        result = []
        for v in sorted(matches, key=build, reverse=True):
            d = str(matches[v].get("releasedDate") or "")[:10]
            result.append(f"{v} (released {d})" if d else v)
        return result

    def _release_catalog_versions(self, image_type):
        """Index raw catalog versions by component, image type, and bundle ID."""
        try:
            releases = self.client.elements(
                "/v1/releases/vcf/release-components",
                {"imageType": image_type, "lifecycleManagedBy": "SDDC_MANAGER_VCF"},
            )
        except SddcHttpError as exc:
            if exc.status_code not in UNSUPPORTED_CATALOG_HTTP:
                raise
            return {}

        versions = {}
        for release in releases:
            for component in release.get("components") or []:
                component_name = component.get("name")
                if not component_name:
                    continue
                for version in component.get("versions") or []:
                    product_version = version.get("productVersion")
                    if not product_version:
                        continue
                    artifacts = version.get("artifacts") or {}
                    for bundle in artifacts.get("bundles") or []:
                        bundle_id = bundle.get("id")
                        if bundle_id and bundle.get("type") == image_type:
                            key = (component_name, image_type, bundle_id)
                            versions.setdefault(key, set()).add(product_version)
        return versions

    def _upgrade_bundles(self, bundles, component_type, image_type, *, target_version=None):
        """Match depot bundles, using the release catalog for supported UNKNOWN entries."""
        catalog = None
        for bundle in bundles:
            typed = _matching_components(bundle, component_type, image_type)
            bundle_spec = (component_type, image_type, bundle.get("type"))
            if bundle_spec not in UNKNOWN_IMAGE_CATALOG_FALLBACKS:
                if typed:
                    yield bundle
                continue

            components = [
                item
                for item in bundle.get("components") or []
                if (item.get("type") or item.get("softwareType")) == component_type
            ]
            if len(components) != 1:
                continue
            component = components[0]
            version = component.get("toVersion")
            try:
                target = _version(version)
            except CommandExecutionError:
                if typed:
                    yield bundle
                continue
            if typed:
                yield {**bundle, "_sddc_patch_target_version": version}
            elif component.get("imageType") == "UNKNOWN" and target[1] and bundle.get("id"):
                if not _version_match(target_version, version):
                    continue
                if catalog is None:
                    catalog = self._release_catalog_versions(image_type)
                key = (component_type, image_type, bundle["id"])
                versions = catalog.get(key, ())
                if any(_version(product_version) == target for product_version in versions):
                    yield {**bundle, "_sddc_patch_target_version": version}

    def depot_sync_info(self):
        """Return the SDDC Manager depot sync status (``syncStatus``, ``errorMessage``)."""
        return self.client.get(DEPOT_SYNC_PATH)

    @staticmethod
    def _sync_running(info):
        status = str((info or {}).get("syncStatus", "")).upper()
        return status in ACTIVE_DEPOT_SYNC

    def sync_depot(self, timeout=3600, interval=30):
        """Refresh the online depot, then wait until the sync ends.

        A sync that is already running is waited on instead of started again.
        Raises if the sync fails or does not finish within *timeout* seconds.
        """
        deadline, interval = poll_settings(timeout, interval)
        info = self.depot_sync_info()
        if not self._sync_running(info):
            started = self.client.patch(DEPOT_SYNC_PATH, expected=(200, 201, 202, 204))
            info = started if started.get("syncStatus") else self.depot_sync_info()
        while self._sync_running(info):
            if time.monotonic() >= deadline:
                raise CommandExecutionError("Timed out waiting for the SDDC Manager depot sync")
            time.sleep(min(interval, max(0, deadline - time.monotonic())))
            info = self.depot_sync_info()
        status = str(info.get("syncStatus", "")).upper()
        if "FAIL" in status or "ERROR" in status:
            raise CommandExecutionError(
                "SDDC Manager depot sync failed: " + str(info.get("errorMessage") or status)
            )
        return info

    def find_bundle(self, component_type, target_version=None, status=None, *, image_type):
        if target_version == "latest":
            bundle = self.latest_bundle(component_type, image_type)
            if bundle and (status is None or bundle.get("downloadStatus") == status):
                return bundle
            return None
        component_type = _api_component(component_type)
        bundles = self.client.elements("/v1/bundles")
        matches = [
            bundle
            for bundle in self._upgrade_bundles(
                bundles, component_type, image_type, target_version=target_version
            )
            if _version_match(target_version, bundle_target_version(bundle))
        ]
        versions = {bundle_target_version(bundle) for bundle in matches}
        if len(versions) > 1:
            raise CommandExecutionError(
                f"Multiple {component_type} bundle versions match {target_version}: {sorted(versions)}; "
                "pass an exact build such as 9.1.0-12345678"
            )
        if status is not None:
            matches = [b for b in matches if b.get("downloadStatus") == status]
        # The same build can be listed more than once (e.g. one downloaded and one
        # pending, or online-depot and offline-uploaded copies). Prefer a downloaded
        # entry; among entries in the same status, take the first one.
        for b in matches:
            if b.get("downloadStatus") == "SUCCESSFUL":
                return b
        return matches[0] if matches else None

    def latest_bundle(self, component_type, image_type):
        """Return the newest bundle of a component in the depot, or ``None``."""
        component_type = _api_component(component_type)
        best, best_key = None, None
        bundles = self.client.elements("/v1/bundles")
        for b in self._upgrade_bundles(bundles, component_type, image_type):
            try:
                parts, build = _version(bundle_target_version(b))
            except CommandExecutionError:
                continue  # a bundle with a non-release version cannot be ranked
            key = (
                parts,
                int(build) if str(build).isdigit() else 0,
                b.get("downloadStatus") == "SUCCESSFUL",
            )
            if best is None or key > best_key:
                best, best_key = b, key
        return best

    def ensure_bundle_download(self, component_type, target_version, *, image_type, bundle=None):
        validate_target_version(target_version)
        b = (
            bundle
            if bundle is not None
            else self.find_bundle(component_type, target_version, image_type=image_type)
        )
        if b and b.get("downloadStatus") == "SUCCESSFUL":
            return {
                "changed": False,
                "bundleId": b["id"],
                "version": b.get("version"),
                "downloadStatus": "SUCCESSFUL",
                "alreadyDownloaded": True,
            }
        if not b:
            raise CommandExecutionError(
                f"No {component_type} bundle found for target {target_version}"
            )
        if b.get("downloadStatus") in ACTIVE_BUNDLE_DOWNLOAD:
            return {
                "changed": False,
                "bundleId": b["id"],
                "version": b.get("version"),
                "downloadStatus": b["downloadStatus"],
                "alreadyDownloaded": False,
            }
        resp = self.client.patch(
            f"/v1/bundles/{b['id']}", {"bundleDownloadSpec": {"downloadNow": True}}
        )
        return {
            "changed": True,
            "bundleId": b["id"],
            "version": b.get("version"),
            "taskId": resp.get("id"),
            "downloadStatus": b.get("downloadStatus"),
            "alreadyDownloaded": False,
        }

    def wait_bundle(self, bundle_id, timeout=14400, interval=60):
        deadline, interval = poll_settings(timeout, interval)
        last = None
        while time.monotonic() < deadline:
            last = self.client.get(f"/v1/bundles/{_id(bundle_id, 'bundle_id')}")
            st = str(last.get("downloadStatus", "UNKNOWN")).upper()
            self.log.info("VCF bundle %s downloadStatus=%s", bundle_id, st)
            if st == "SUCCESSFUL":
                return {"bundleId": bundle_id, "downloadStatus": st, "changed": True}
            if st in BUNDLE_TERMINAL:
                raise CommandExecutionError(f"Bundle {bundle_id} download ended with {st}")
            time.sleep(min(interval, max(0, deadline - time.monotonic())))
        raise CommandExecutionError(f"Timed out waiting for bundle {bundle_id}")

    def management_domain_id(self):
        domains = self.client.elements("/v1/domains")
        matches = {d.get("id") for d in domains if str(d.get("type", "")).upper() == "MANAGEMENT"}
        if len(matches) != 1:
            raise CommandExecutionError("Could not determine a unique management domain id")
        return _id(matches.pop(), "management domain id")

    def resolve_domain_id(self, domain_id=None, domain_name=None):
        if domain_id is not None:
            return _id(domain_id, "domain_id")
        if not isinstance(domain_name, str) or not domain_name.strip():
            raise CommandExecutionError("A valid domain_id or nonempty domain_name is required")
        matches = [
            domain
            for domain in self.client.elements("/v1/domains")
            if domain.get("name") == domain_name
        ]
        if len(matches) != 1:
            raise CommandExecutionError(
                f"Expected one SDDC Manager domain named {domain_name!r}; found {len(matches)}"
            )
        return _id(matches[0].get("id"), "domain_id")

    def resolve_cluster_id(self, domain_id, cluster_name):
        if not isinstance(cluster_name, str) or not cluster_name.strip():
            raise CommandExecutionError("A nonempty cluster_name is required")
        matches = [
            cluster
            for cluster in self.client.elements(
                "/v1/clusters", {"domainId": _id(domain_id, "domain_id")}
            )
            if cluster.get("name") == cluster_name
        ]
        if len(matches) != 1:
            raise CommandExecutionError(
                f"Expected one cluster named {cluster_name!r} in domain {domain_id}; found {len(matches)}"
            )
        return _id(matches[0].get("id"), "cluster_id")

    def current_domain_version(self, domain_id):
        releases = self.client.elements("/v1/releases", {"domainId": _id(domain_id, "domain_id")})
        versions = {r.get("version") for r in releases if r.get("version")}
        if len(versions) != 1:
            raise CommandExecutionError("Could not resolve a unique current domain release")
        return versions.pop()

    def domain_release(self, domain_id):
        return self.client.get(f"/v1/releases/domains/{_id(domain_id, 'domain_id')}")

    def _configuration_tasks(self, domain_id):
        return {
            _id(task.get("id"), "task_id"): task
            for task in self.client.elements("/v1/tasks", {"resourceId": domain_id})
            if task.get("type") == "CONFIGURATION_RECONCILIATION"
            and any(
                resource.get("type") == "DOMAIN" and resource.get("resourceId") == domain_id
                for resource in task.get("resources") or []
            )
        }

    def reconcile_configuration(self, domain_id, *, dry_run=False, timeout=7200, interval=60):
        """Apply all applicable domain configuration upgrades and wait for the task."""
        domain_id = _id(domain_id, "domain_id")
        poll_settings(timeout, interval)
        scope = {"resourceId": domain_id}
        pending = self.client.elements(CONFIG_DRIFTS_PATH, scope)
        result = {
            "changed": bool(pending),
            "domainId": domain_id,
            "configurationIds": [_id(item.get("id"), "config_id") for item in pending],
        }
        if boolean(dry_run):
            return result

        known = self._configuration_tasks(domain_id)
        active = [
            task_id
            for task_id, task in known.items()
            if str(task.get("status", "")).upper().replace(" ", "_")
            not in SUCCESS_UPGRADE | FAIL_UPGRADE | {"COMPLETED"}
        ]
        if len(active) > 1:
            raise CommandExecutionError(
                f"Multiple configuration reconciliation tasks for {domain_id}"
            )
        if active:
            task_id = active[0]
            result["changed"] = False
        elif not pending:
            return result
        else:
            try:
                task = self.client.post(
                    CONFIG_RECONCILIATIONS_PATH,
                    {"reconciliationForResources": [{**scope, "applyAll": True}]},
                    expected=(202,),
                )
                task_id = _id(task.get("id"), "task_id")
            except (SddcConnectionError, SddcHttpError) as exc:
                if isinstance(exc, SddcHttpError) and exc.status_code not in TRANSIENT_HTTP:
                    raise
                new = self._configuration_tasks(domain_id).keys() - known.keys()
                if len(new) != 1:
                    raise CommandExecutionError(
                        f"Configuration reconciliation outcome unknown for {domain_id}; "
                        "inspect SDDC Manager tasks before retrying"
                    ) from exc
                task_id = new.pop()
        self.client.wait_task(
            task_id, timeout=timeout, interval=interval, collection=CONFIG_RECONCILIATIONS_PATH
        )
        return {**result, "taskId": task_id}

    def _release_scope(self, domain_id):
        domain = self.client.get(f"/v1/domains/{domain_id}")
        if domain.get("id") != domain_id:
            raise CommandExecutionError("Could not verify the domain identity")
        nsx_id = (domain.get("nsxtCluster") or {}).get("id")
        if nsx_id:
            nsx = self.client.get(f"/v1/nsxt-clusters/{_id(nsx_id, 'NSX cluster id')}")
            associations = nsx.get("domains") or []
            if not associations or any(entry.get("id") != domain_id for entry in associations):
                raise CommandExecutionError(
                    "Domain release preparation requires an unambiguous NSX association "
                    "with only the selected domain; review shared domain plans in SDDC Manager"
                )

    def _wait_release_validation(self, validation, timeout, interval):
        deadline, interval = poll_settings(timeout, interval)
        validation_id = _id(validation.get("id"), "domain release validation id")
        while True:
            status = validation.get("executionStatus")
            if status == "COMPLETED":
                checks = validation.get("validationChecks") or []
                if validation.get("resultStatus") != "SUCCEEDED" or any(
                    check.get("resultStatus") != "SUCCEEDED" for check in checks
                ):
                    findings = "; ".join(
                        f"{check.get('name') or check.get('description') or 'check'}: "
                        f"{check.get('resultStatus')} "
                        f"{(check.get('errorResponse') or {}).get('errorCode') or ''}"
                        for check in checks
                        if check.get("resultStatus") != "SUCCEEDED"
                    )
                    raise CommandExecutionError(
                        f"Domain release validation {validation_id}: "
                        f"{validation.get('resultStatus')}; {findings or 'inspect validation checks'}"
                    )
                return validation_id
            if status != "IN_PROGRESS":
                raise CommandExecutionError(
                    f"Domain release validation {validation_id} has unexpected status {status}"
                )
            if time.monotonic() >= deadline:
                raise CommandExecutionError(
                    f"Timed out waiting for domain release validation {validation_id}"
                )
            time.sleep(min(interval, max(0, deadline - time.monotonic())))
            validation = self.client.get(f"/v1/releases/domains/validations/{validation_id}")

    def prepare_domain_release(
        self, target_release, domain_id, *, dry_run=False, timeout=7200, interval=60
    ):
        """Reconcile the domain's saved target release without starting an upgrade."""
        validate_target_release(target_release)
        domain_id = _id(domain_id, "domain_id")
        poll_settings(timeout, interval)
        dry_run = boolean(dry_run)
        current = self.domain_release(domain_id)
        if current.get("targetVersion") == target_release:
            return {"changed": False, "domainId": domain_id, "targetRelease": target_release}
        if (
            current.get("isCustomizedBom")
            or current.get("upgradeSequence")
            or current.get("targetVxRailVersion")
            or not current.get("targetVersion")
            and (current.get("patches") or current.get("targetSddcManagerVersion"))
        ):
            raise CommandExecutionError(
                "The selected domain has a customized or incomplete release plan. "
                "Review the plan in SDDC Manager before changing target_release."
            )
        self._release_scope(domain_id)
        if dry_run:
            return {"changed": True, "domainId": domain_id, "targetRelease": target_release}
        path = f"/v1/releases/domains/{domain_id}"
        body = {"targetVersion": target_release}
        validation = self.client.post(f"{path}/validations", body, expected=(202,))
        validation_id = self._wait_release_validation(validation, timeout, interval)
        latest = self.domain_release(domain_id)
        if latest != current:
            raise CommandExecutionError("Domain release plan changed during validation; inspect it")
        self._release_scope(domain_id)
        try:
            self.client.patch(path, body, expected=(200,))
        except (SddcConnectionError, SddcHttpError) as exc:
            if (
                isinstance(exc, SddcHttpError)
                and exc.status_code not in TRANSIENT_RELEASE_SAVE_HTTP
            ):
                raise
            if self.domain_release(domain_id).get("targetVersion") != target_release:
                raise CommandExecutionError(
                    "Domain release save outcome unknown; inspect the saved plan before retrying"
                ) from exc
        else:
            if self.domain_release(domain_id).get("targetVersion") != target_release:
                raise CommandExecutionError("Domain release save could not be verified")
        return {
            "changed": True,
            "domainId": domain_id,
            "targetRelease": target_release,
            "validationId": validation_id,
        }

    def assess_upgrade(self, component, domain, bundle, options, *, completed=False):
        return assess(self, component, domain, bundle, options, completed=completed)

    def plan(
        self,
        component_type,
        target_version=None,
        domain_id=None,
        *,
        image_type,
        domain_name=None,
    ):
        validate_target_version(target_version)
        domain_id = self.resolve_domain_id(domain_id, domain_name)
        resource = self.resolve_upgrade_resource(domain_id, component_type)
        b = self.find_bundle(component_type, target_version, "SUCCESSFUL", image_type=image_type)
        if not b:
            raise CommandExecutionError("Target bundle is not downloaded successfully")
        return {
            "domainId": domain_id,
            "bundleId": b["id"],
            "targetVersion": bundle_target_version(b),
            "releasedDate": b.get("releasedDate"),
            "sddcManager": urlsplit(self.client.base_url).hostname,
            "resourceId": resource,
        }

    def component_absence_reason(self, component_type, domain_id, cluster_id=None):
        """Return the inventory reason an upgrade component is absent, if any."""
        ctype = _component(component_type)
        if ctype in {"SDDC_MANAGER", "HOST"}:
            return None
        domain = self.client.get(f"/v1/domains/{_id(domain_id, 'domain_id')}")
        if not domain or domain.get("id", domain_id) != domain_id:
            raise CommandExecutionError(f"Cannot verify selected domain {domain_id}")
        if ctype == "HCX" and not domain.get("hcxManagers"):
            return "HCX is not deployed in the domain"
        if ctype in {"NSX_T_MANAGER", "NSX_EDGE"} and not (domain.get("nsxtCluster") or {}).get(
            "id"
        ):
            return "NSX is not deployed in the domain"
        if ctype == "VCENTER" and not domain.get("vcenters"):
            return "the domain has no vCenter"
        return None

    def _nsxt_fqdn(self, domain_id):
        d = self.client.get(f"/v1/domains/{domain_id}")
        return (d.get("nsxtCluster") or {}).get("vipFqdn")

    def _edge_clusters(self, domain_id):
        domain_id = _id(domain_id, "domain_id")
        data = self.client.get(f"/v1/upgradables/domains/{domain_id}/nsxt")
        rows = data.get("nsxtEdgeClusters")
        if data.get("domainId") not in (None, domain_id) or not isinstance(rows, list):
            raise CommandExecutionError(f"Cannot verify NSX Edge inventory for domain {domain_id}")
        return rows

    def resolve_edge_cluster(self, domain_id, *, cluster_id=None, cluster_name=None):
        """Look up one Edge in the domain's LCM inventory, even after its bundle completes."""
        if cluster_id is not None:
            field, target = "id", _id(cluster_id, "cluster_id")
        else:
            if not isinstance(cluster_name, str) or not cluster_name.strip():
                raise CommandExecutionError("A nonempty cluster_name is required")
            field, target = "name", cluster_name
        matches = [row for row in self._edge_clusters(domain_id) if row.get(field) == target]
        if len(matches) != 1:
            raise CommandExecutionError(
                f"Expected one NSX Edge cluster {target!r} in domain {domain_id}"
            )
        _id(matches[0].get("id"), "cluster_id")
        return matches[0]

    def build_upgrade_payload(  # pylint: disable=too-many-locals
        self,
        domain_id,
        bundle_id,
        target_version,
        component_type,
        draft_mode=None,
        schedule_for_later=None,
        scheduled_timestamp=None,
        cluster_id=None,
        personality_id=None,
        nsx_mp_upgrade=True,
        nsx_datapath_appliance_upgrade=False,
        nsx_edge_only_upgrade=False,
        nsx_host_clusters_upgrade_parallel=False,
        nsx_edge_clusters_upgrade_parallel=False,
        vcenter_upgrade_mechanism=None,
        vcenter_appliance_size=None,
        vcenter_appliance_storage_size=None,
        vcenter_network_mode=None,
        vcenter_temporary_ip=None,
        vcenter_temporary_subnet_mask=None,
        vcenter_temporary_gateway=None,
        parallel_upgrade=True,
        esx_enable_quickboot=True,
        esx_enable_quick_patch=True,
        esx_evacuate_offline_vms=True,
        esx_pre_remediation_power_action="DO_NOT_CHANGE_VMS_POWER_STATE",
        esx_silence_vsan_hcl_during_upgrade=None,
        esx_enforce_hcl_validation=False,
        esx_upgrade_failure_action="RETRY",
        esx_upgrade_failure_retry_count=3,
        esx_upgrade_failure_retry_delay=300,
        esx_quick_patch_mode=None,
    ):
        nsx_edge = _component(component_type) == "NSX_EDGE"
        if nsx_edge:
            # Datapath (Edge) phase only. Skip the management plane with isMpUpgrade=false.
            nsx_mp_upgrade = False
            nsx_datapath_appliance_upgrade = True
            nsx_edge_only_upgrade = False
        component_type = _api_component(component_type)
        _id(domain_id, "domain_id")
        _id(bundle_id, "bundle_id")
        if not target_version:
            raise CommandExecutionError("target_version is required")
        _version(target_version)
        schedule_for_later = validate_schedule(schedule_for_later, scheduled_timestamp)
        if draft_mode is None:
            draft_mode = component_type != "SDDC_MANAGER"
        draft_mode = boolean(draft_mode, "draft_mode")
        if component_type == "SDDC_MANAGER" and draft_mode:
            raise CommandExecutionError("SDDC_MANAGER does not support draft mode")
        # Direct vCenter creation starts the upgrade. The orchestrator runs the precheck first.
        if component_type not in {"SDDC_MANAGER", "VCENTER"} and not draft_mode:
            raise CommandExecutionError("NSX and HOST require draft mode and prechecks")
        resource_type = "CLUSTER" if component_type == "HOST" else "DOMAIN"
        if component_type == "HOST" and (not cluster_id or not personality_id):
            raise CommandExecutionError("HOST upgrade requires cluster_id and personality_id")

        if component_type == "HOST":
            _id(cluster_id, "cluster_id")
            _id(personality_id, "personality_id")
            cluster = self.client.get(f"/v1/clusters/{cluster_id}")
            if (cluster.get("domain") or {}).get("id") != domain_id:
                raise CommandExecutionError("HOST cluster does not belong to the selected domain")
        if component_type == "VCENTER":
            if vcenter_network_mode is not None:
                vcenter_network_mode = str(vcenter_network_mode).upper()
            if vcenter_network_mode not in {None, "AUTOMATIC", "STATIC"}:
                raise CommandExecutionError(
                    "vcenter_network_mode must be AUTOMATIC (DHCP) or STATIC"
                )
            static_fields = {
                "vcenter_temporary_ip": vcenter_temporary_ip,
                "vcenter_temporary_subnet_mask": vcenter_temporary_subnet_mask,
                "vcenter_temporary_gateway": vcenter_temporary_gateway,
            }
            if vcenter_network_mode == "STATIC":
                missing = [k for k, val in static_fields.items() if not val]
                if missing:
                    raise CommandExecutionError(f"STATIC temporary networking requires {missing}")
                for key, val in static_fields.items():
                    try:
                        ipaddress.IPv4Address(str(val))
                    except ValueError as exc:
                        raise CommandExecutionError(f"{key} is not a valid IPv4 address") from exc
            elif any(static_fields.values()):
                raise CommandExecutionError(
                    "vcenter_temporary_* addresses require vcenter_network_mode=STATIC"
                )
        if component_type == "NSX_T_MANAGER" and not (
            boolean(nsx_mp_upgrade) or boolean(nsx_datapath_appliance_upgrade)
        ):
            raise CommandExecutionError("At least one NSX upgrade phase must be enabled")
        spec = {"resourceId": cluster_id if component_type == "HOST" else domain_id}
        if component_type == "HOST":
            spec.update(
                {
                    "type": "CLUSTER",
                    "personalitySpec": {"personalityId": personality_id},
                    "esxUpgradeOptionsSpec": {
                        "enableQuickboot": boolean(esx_enable_quickboot),
                        "enableQuickPatch": boolean(esx_enable_quick_patch),
                        "evacuateOfflineVms": boolean(esx_evacuate_offline_vms),
                        "preRemediationPowerAction": esx_pre_remediation_power_action,
                        "enforceHclValidation": boolean(esx_enforce_hcl_validation),
                        "esxUpgradeFailureAction": {
                            "action": esx_upgrade_failure_action,
                            "retryCount": int(esx_upgrade_failure_retry_count),
                            "retryDelay": int(esx_upgrade_failure_retry_delay),
                        },
                    },
                }
            )
            if esx_silence_vsan_hcl_during_upgrade is not None:
                spec["esxUpgradeOptionsSpec"].update(
                    self.api.host_vsan_hcl_options(esx_silence_vsan_hcl_during_upgrade)
                )
            if esx_quick_patch_mode is not None:
                spec["esxUpgradeOptionsSpec"]["quickPatchOptions"] = {
                    "quickPatchMode": esx_quick_patch_mode
                }
        elif component_type == "SDDC_MANAGER":
            spec["toVersion"] = str(target_version).split(" ", 1)[0]

        if draft_mode:
            spec["upgradeNow"] = False
        elif schedule_for_later is not None:
            spec["upgradeNow"] = not schedule_for_later
            if schedule_for_later:
                spec["scheduledTimestamp"] = scheduled_timestamp

        payload = {
            "bundleId": bundle_id,
            "draftMode": boolean(draft_mode),
            "resourceType": resource_type,
            "resourceUpgradeSpecs": [spec],
        }
        if component_type == "HOST":
            payload["parallelUpgrade"] = boolean(parallel_upgrade)
        elif component_type == "NSX_T_MANAGER":
            fqdn = self._nsxt_fqdn(domain_id)
            if not fqdn:
                raise CommandExecutionError(f"No nsxtCluster.vipFqdn found for domain {domain_id}")
            payload["nsxtUpgradeUserInputSpecs"] = [
                self.api.nsx_upgrade_spec(
                    fqdn,
                    edge=nsx_edge,
                    mp=boolean(nsx_mp_upgrade),
                    datapath=boolean(nsx_datapath_appliance_upgrade),
                    edge_only=boolean(nsx_edge_only_upgrade),
                    host_parallel=boolean(nsx_host_clusters_upgrade_parallel),
                    edge_parallel=boolean(nsx_edge_clusters_upgrade_parallel),
                )
            ]
            if nsx_edge and cluster_id is not None:
                payload["nsxtUpgradeUserInputSpecs"][0]["nsxtEdgeClusterUpgradeSpecs"] = [
                    {"edgeClusterId": _id(cluster_id, "cluster_id")}
                ]
        elif component_type == "VCENTER":
            # When omitted, SDDC Manager selects the mechanism for the versions.
            v = {"resourceId": domain_id}
            if vcenter_upgrade_mechanism is not None:
                v["upgradeMechanism"] = vcenter_upgrade_mechanism
            if vcenter_appliance_size or vcenter_appliance_storage_size:
                v["targetVcenterAppliance"] = {}
                if vcenter_appliance_size:
                    v["targetVcenterAppliance"]["applianceSize"] = vcenter_appliance_size
                if vcenter_appliance_storage_size:
                    v["targetVcenterAppliance"]["storageSize"] = vcenter_appliance_storage_size
            if vcenter_network_mode is not None:
                v["temporaryNetwork"] = {"networkMode": vcenter_network_mode}
                if vcenter_network_mode == "STATIC":
                    v["temporaryNetwork"].update(
                        {
                            "ipAddress": vcenter_temporary_ip,
                            "subnetMask": vcenter_temporary_subnet_mask,
                            "gateway": vcenter_temporary_gateway,
                        }
                    )
            if len(v) > 1:
                payload["vcenterUpgradeUserInputSpecs"] = [v]

        return payload

    def create_upgrade(
        self,
        domain_id,
        bundle_id,
        target_version,
        component_type,
        **options,
    ):
        """Create from the same validated payload used by read-only preflight."""
        payload = self.build_upgrade_payload(
            domain_id, bundle_id, target_version, component_type, **options
        )
        draft_mode = payload["draftMode"]
        if not draft_mode:
            validate_schedule(
                options.get("schedule_for_later"),
                options.get("scheduled_timestamp"),
                required=True,
                future=True,
            )
        assessment = self.assess_upgrade(
            component_type, domain_id, {"id": bundle_id, "downloadStatus": "SUCCESSFUL"}, options
        )
        if assessment.status == "COMPLETED":
            return {
                "changed": False,
                "status": "COMPLETED",
                "skipped": True,
                "source": assessment.source,
            }
        assessment.check(component_type, domain_id, bundle_id, direct=not draft_mode)
        resp = self.client.post("/v1/upgrades", payload)
        task_id = resp.get("id")
        upgrade_id = None
        for r in resp.get("resources", []) if isinstance(resp, dict) else []:
            if r.get("type") == "UPGRADE_ID":
                upgrade_id = r.get("resourceId")
                break
        upgrade_id = upgrade_id or task_id
        if not upgrade_id:
            raise CommandExecutionError("Upgrade creation returned no usable id")
        return {
            "changed": True,
            "upgradeId": upgrade_id,
            "taskId": task_id,
            "draftModeUsed": boolean(draft_mode),
            "domainId": domain_id,
            "bundleId": bundle_id,
            "targetVersion": target_version,
            "response": resp,
        }

    def execute_upgrade(self, upgrade_id, schedule_for_later=False, scheduled_timestamp=None):
        _id(upgrade_id, "upgrade_id")
        schedule_for_later = validate_schedule(
            schedule_for_later, scheduled_timestamp, required=True
        )
        status = str(self.upgrade_status(upgrade_id).get("status", "")).upper()
        if status in SUCCESS_UPGRADE | ACTIVE_UPGRADE:
            return {"changed": False, "upgradeStatus": status}
        if status != "DRAFT":
            raise CommandExecutionError(
                f"Upgrade {upgrade_id} cannot execute from {status or 'UNKNOWN'}"
            )
        validate_schedule(schedule_for_later, scheduled_timestamp, required=True, future=True)
        if schedule_for_later:
            body = {"scheduledTimestamp": scheduled_timestamp, "upgradeNow": False}
        else:
            body = {"upgradeNow": True}
        return {
            "changed": True,
            "response": self.client.patch(f"/v1/upgrades/{upgrade_id}", body),
        }

    def wait_draft(self, upgrade_id, timeout=7200, interval=60):
        deadline, interval = poll_settings(timeout, interval)
        while time.monotonic() < deadline:
            status = str(self.upgrade_status(upgrade_id).get("status", "")).upper()
            if status == "DRAFT":
                return
            if status not in DRAFT_CREATION_IN_PROGRESS:
                raise CommandExecutionError(f"Expected DRAFT upgrade; found {status or 'UNKNOWN'}")
            time.sleep(min(interval, max(0, deadline - time.monotonic())))
        raise CommandExecutionError("Timed out waiting for draft creation")

    def upgrade_status(self, upgrade_id):
        return self.client.get(f"/v1/upgrades/{_id(upgrade_id, 'upgrade_id')}")

    def retry_upgrade(self, task_id):
        return self.client.patch(f"/v1/tasks/{_id(task_id, 'task_id')}", {})

    def manager_version(self):
        """Return the (major, minor) version of the connected SDDC Manager."""
        managers = self.client.elements("/v1/sddc-managers")
        host = urlsplit(self.client.base_url).hostname or ""
        matching = [
            manager
            for manager in managers
            if str(manager.get("fqdn") or "").rstrip(".").lower() == host.rstrip(".").lower()
        ]
        # An IP address or DNS alias need not appear as the inventory FQDN. A
        # single manager is unambiguous; do not guess when inventory has several.
        if not matching and len(managers) == 1:
            matching = managers
        if len(matching) != 1 or not matching[0].get("version"):
            raise CommandExecutionError("Cannot determine SDDC Manager API version for upgrade")
        return _version(matching[0]["version"])[0][:2]

    @property
    def api(self):
        """Read the manager version for each use: an upgrade can change it during a run."""
        return vcf_upgrade_api.for_version(self.manager_version())

    def active_bundle(self, domain_id, component_type, options):
        """Resolve an unfinished upgrade before choosing a newer catalog build."""
        rows = self.client.elements("/v1/upgrades", {"domainId": domain_id})
        matches = {}
        for row in rows:
            if row.get("status") in SUCCESS_UPGRADE | FAIL_UPGRADE:
                continue
            bid = _id(row.get("bundleId"), "bundle_id")
            bundle = self.client.get(f"/v1/bundles/{bid}")
            bundle = next(
                self._upgrade_bundles([bundle], _api_component(component_type), "PATCH"), None
            )
            if bundle is None:
                continue
            upgrade = self.find_upgrade(domain_id, bid, component_type, options)
            if upgrade and upgrade["status"] not in SUCCESS_UPGRADE | FAIL_UPGRADE:
                matches[bid] = bundle
        if len(matches) > 1:
            raise CommandExecutionError(
                f"Multiple active bundle targets for {component_type}: {sorted(matches)}"
            )
        return next(iter(matches.values()), None)

    def find_upgrade(self, domain_id, bundle_id, component_type, options):
        """Recover a single upgrade for this domain, bundle, resource and NSX phase."""
        matches = {}
        scope = options.get("cluster_id") if component_type == "HOST" else domain_id
        rows = self.client.elements("/v1/upgrades", {"domainId": domain_id, "bundleId": bundle_id})
        # Upgrade tasks are indexed by BUNDLE even when the new upgrade is not
        # yet returned by the domain history. Hydrate their UPGRADE_ID to verify scope.
        ids = {row.get("id") for row in rows}
        for task in self.client.elements("/v1/tasks", {"resourceId": bundle_id}):
            resources = task.get("resources") or []
            upgrade_ids = {r.get("resourceId") for r in resources if r.get("type") == "UPGRADE_ID"}
            if not upgrade_ids:
                if (
                    "UPGRADE" in str(task.get("type") or "")
                    and task.get("status") not in SUCCESS_UPGRADE | FAIL_UPGRADE
                ):
                    raise CommandExecutionError(
                        f"Cannot resolve upgrade ID for task {task.get('id')}"
                    )
                continue
            if len(upgrade_ids) != 1 or not any(
                r.get("type") == "BUNDLE" and r.get("resourceId") == bundle_id for r in resources
            ):
                raise CommandExecutionError(
                    f"Cannot confirm upgrade scope for task {task.get('id')}"
                )
            uid = upgrade_ids.pop()
            if uid not in ids:
                rows.append({"id": uid, "bundleId": bundle_id})
                ids.add(uid)
        for row in rows:
            if row.get("bundleId") not in (None, bundle_id):
                continue
            uid = _id(row.get("id"), "upgrade_id")
            detail = self.upgrade_status(uid)
            if detail.get("bundleId") != bundle_id:
                raise CommandExecutionError(f"Cannot confirm bundle for upgrade {uid}")
            # A cancelled attempt is history on a subsequent run, not work to resume.
            if detail.get("status") == "CANCELLED":
                continue
            resources = detail.get("resourceUpgradeSpecs") or []
            if not resources or not all(r.get("resourceId") for r in resources):
                raise CommandExecutionError(f"Cannot confirm resource scope for upgrade {uid}")
            if detail.get("resourceType") not in (
                None,
                "CLUSTER" if component_type == "HOST" else "DOMAIN",
            ):
                continue
            if scope not in {r["resourceId"] for r in resources}:
                continue
            if len(resources) != 1:
                raise CommandExecutionError(f"Upgrade {uid} includes additional resources")
            if component_type in {"NSX_T_MANAGER", "NSX_EDGE"}:
                nsx = detail.get("nsxtUpgradeUserInputSpec") or {}
                if not self.api.nsx_phase_matches(uid, nsx, component_type, options):
                    continue
            if detail.get("status") in REPLACEABLE_UPGRADE_FAILURES:
                task_id = _id(detail.get("taskId") or uid, "task_id")
                task = self.client.get(f"/v1/tasks/{task_id}")
                if (
                    task.get("id") != task_id
                    or str(task.get("status") or "").upper() != "FAILED"
                    or not isinstance(task.get("isRetryable"), bool)
                ):
                    raise CommandExecutionError(
                        f"Cannot determine retryability of failed upgrade {uid} task {task_id}"
                    )
                if not task["isRetryable"]:
                    continue
                detail = dict(detail, _retryable_task_id=task_id)
            if (
                component_type == "HOST"
                and options.get("personality_id")
                and detail.get("status") not in SUCCESS_UPGRADE
            ):
                personality_id = (resources[0].get("personalitySpec") or {}).get("personalityId")
                if personality_id != options["personality_id"]:
                    raise CommandExecutionError(
                        f"Upgrade {uid} has a different or unknown HOST personality"
                    )
            matches[uid] = dict(detail, id=uid)
        unfinished = {
            uid: detail
            for uid, detail in matches.items()
            if detail["status"] not in SUCCESS_UPGRADE
        }
        if unfinished:
            matches = unfinished
        elif len(matches) > 1:
            if not all(
                isinstance(item.get("endTime"), int) and item["endTime"] > 0
                for item in matches.values()
            ):
                raise CommandExecutionError(
                    f"Multiple matching upgrades without completion times: {sorted(matches)}"
                )
            latest = max(item["endTime"] for item in matches.values())
            matches = {uid: item for uid, item in matches.items() if item["endTime"] == latest}
        if len(matches) > 1:
            raise CommandExecutionError(f"Multiple matching upgrades: {sorted(matches)}")
        match = next(iter(matches.values()), None)
        if match and component_type == "HOST" and options.get("personality_id"):
            resource = match["resourceUpgradeSpecs"][0]
            if (resource.get("personalitySpec") or {}).get("personalityId") != options[
                "personality_id"
            ]:
                return None
        return match

    @staticmethod
    def validate_recovered_options(upgrade, payload):
        """Verify requested options against fields returned by the upgrade detail API."""

        def confirm(actual, expected, path):
            if isinstance(expected, dict):
                for field, value in expected.items():
                    confirm((actual or {}).get(field), value, f"{path}.{field}")
            elif path == "NSX options.nsxtEdgeClusterUpgradeSpecs":
                if not isinstance(actual, list) or len(actual) != len(expected):
                    raise CommandExecutionError(
                        f"Cannot confirm {path} for upgrade {upgrade['id']}"
                    )
                for actual_entry, expected_entry in zip(actual, expected):
                    confirm(actual_entry, expected_entry, path + "[]")
            elif actual != expected:
                raise CommandExecutionError(f"Cannot confirm {path} for upgrade {upgrade['id']}")

        if payload.get("vcenterUpgradeUserInputSpecs"):
            expected = dict(payload["vcenterUpgradeUserInputSpecs"][0])
            expected.pop("resourceId")  # matched through resourceUpgradeSpecs
            confirm(upgrade.get("vcenterUpgradeUserInputSpec"), expected, "vCenter options")
        if payload.get("nsxtUpgradeUserInputSpecs"):
            confirm(
                upgrade.get("nsxtUpgradeUserInputSpec"),
                payload["nsxtUpgradeUserInputSpecs"][0],
                "NSX options",
            )
        if payload.get("resourceType") == "CLUSTER":
            confirm(
                upgrade.get("parallelUpgrade"),
                payload["parallelUpgrade"],
                "parallelUpgrade",
            )
            actual = upgrade["resourceUpgradeSpecs"][0]
            if actual.get("hostsToUpgrade"):
                raise CommandExecutionError(f"Upgrade {upgrade['id']} targets a subset of hosts")
            expected = payload["resourceUpgradeSpecs"][0]
            confirm(
                actual.get("esxUpgradeOptionsSpec"),
                expected["esxUpgradeOptionsSpec"],
                "ESX options",
            )
            confirm(
                actual.get("personalitySpec"),
                expected["personalitySpec"],
                "personalitySpec",
            )

    def find_precheck(self, upgrade_id, domain_id, bundle_id, component_type, *, resource_id=None):
        component_type = _api_component(component_type)
        target = self._component_to_version(bundle_id, component_type)
        release = (
            ".".join(map(str, _version(target)[0])) if component_type == "SDDC_MANAGER" else target
        )
        identities = None
        if resource_id is not None:
            appliance, fqdn = self._appliance_resource(domain_id, component_type)
            if fqdn != resource_id:
                raise CommandExecutionError(
                    "Precheck appliance no longer matches the selected target"
                )
            identities = {resource_id, appliance.get("id")}
            identities.discard(None)
        rows = self.client.get("/v1/system/check-sets", params={"domainId": domain_id})
        if not isinstance(rows, list):
            raise CommandExecutionError("Malformed check-set history")
        matches = []
        for row in rows:
            meta = row.get("metadata") or {}
            if meta.get("upgradeId") != upgrade_id:
                continue
            resources = meta.get("resources") or []
            if not resources and not upgrade_id and meta.get("targetVersion") in {release, target}:
                raise CommandExecutionError(
                    f"Cannot confirm resource for check set {row.get('id')}"
                )
            if (
                upgrade_id
                and not resources
                and resource_id is None
                and meta.get("targetVersion") == target
            ):
                matches.append(row)
                continue
            if not any(
                r.get("type") == component_type
                and r.get("domainId") == domain_id
                and r.get("targetVersion") == target
                and (identities is None or r.get("id") in identities)
                for r in resources
            ):
                continue
            matches.append(row)
        if not matches:
            return None
        # A retry after remediation supersedes a failed check.
        newest = max(row.get("timestamp") or 0 for row in matches)
        latest = [row for row in matches if (row.get("timestamp") or 0) == newest]
        if len(latest) != 1:
            raise CommandExecutionError("Multiple matching check sets have the same timestamp")
        return _id(latest[0].get("id"), "check_set_id")

    def find_personality(self, image_name):
        rows = self.client.elements("/v1/personalities")
        matches = [row for row in rows if row.get("personalityName") == image_name]
        if len(matches) > 1:
            raise CommandExecutionError(f"Multiple personalities named {image_name}")
        return _id(matches[0].get("personalityId"), "personality_id") if matches else None

    def personality_upload_task(self, image_name):
        # LCM personality upload tasks have no resource association. Their generated
        # display name contains the uploaded personality name as the final argument.
        tasks = self.client.elements("/v1/tasks", {"type": "PERSONALITY_UPLOAD"})
        matches = []
        for task in tasks:
            if task.get("type") != "PERSONALITY_UPLOAD":
                continue
            name = str(task.get("name") or "").split()
            if name and name[-1] == image_name:
                matches.append(task)
            elif task.get("status") in ACTIVE_PERSONALITY_UPLOAD and (
                not name or name[-1] == task.get("id")
            ):
                raise CommandExecutionError(
                    f"Cannot identify personality upload task {task.get('id')}"
                )
        if len(matches) > 1:
            raise CommandExecutionError(f"Multiple upload tasks for personality {image_name}")
        return matches[0] if matches else None

    def import_host_personality(self, image_name, vcenter_id, cluster_id):
        """Import the cluster's committed vLCM image and return its personality ID."""
        path = "/v1/personalities"
        task = self.personality_upload_task(image_name)
        if not task:
            task = self.client.post(
                path,
                {
                    "name": image_name,
                    "uploadMode": "REFERRED",
                    "uploadSpecReferredMode": {
                        "vCenterId": vcenter_id,
                        "clusterId": cluster_id,
                    },
                },
            )
        self.client.wait_task(_id(task.get("id"), "personality import task ID"), 900, 10)
        personalities = self.client.elements(path, {"personalityName": image_name})
        matches = [
            row["personalityId"]
            for row in personalities
            if row.get("personalityName") == image_name and row.get("personalityId")
        ]
        if len(matches) != 1:
            raise CommandExecutionError(f"Expected one imported personality named {image_name}")
        return _id(matches[0], "personality_id")

    def _component_to_version(self, bundle_id, component_type):
        component_type = _api_component(component_type)
        b = self.client.get(f"/v1/bundles/{_id(bundle_id, 'bundle_id')}")
        versions = {c.get("toVersion") for c in _matching_components(b, component_type, "PATCH")}
        if len(versions) == 1 and None not in versions:
            return versions.pop()
        if not versions:
            bundle = next(self._upgrade_bundles([b], component_type, "PATCH"), None)
            if bundle:
                return bundle_target_version(bundle)
        raise CommandExecutionError(
            f"Bundle {bundle_id} has no {component_type} component target version"
        )

    def resolve_upgrade_resource(self, domain_id, component_type, cluster_id=None):
        component_type = _api_component(component_type)
        domain = self.client.get(f"/v1/domains/{_id(domain_id, 'domain_id')}")
        if domain.get("id") != domain_id:
            raise CommandExecutionError(f"Cannot verify selected domain {domain_id}")
        if component_type == "HOST":
            if cluster_id is None:
                return domain_id
            cluster = self.client.get(f"/v1/clusters/{_id(cluster_id, 'cluster_id')}")
            if (cluster.get("domain") or {}).get("id") != domain_id:
                raise CommandExecutionError("HOST cluster does not belong to the selected domain")
            return cluster_id
        if component_type == "HCX":
            return domain_id
        resource, fqdn = self._appliance_resource(domain_id, component_type, domain)
        if component_type == "SDDC_MANAGER":
            host = urlsplit(self.client.base_url).hostname
            addresses = {
                value.rstrip(".").lower() for value in (fqdn, resource.get("ipAddress")) if value
            }
            if not host or host.rstrip(".").lower() not in addresses:
                raise CommandExecutionError(
                    f"Connected SDDC Manager does not match {fqdn} in domain {domain_id}"
                )
        else:
            _id(resource.get("id"), f"{component_type} inventory id")
        return fqdn

    def _appliance_resource(self, domain_id, component_type, domain=None):
        if component_type == "SDDC_MANAGER":
            resources = [
                row
                for row in self.client.elements("/v1/sddc-managers")
                if (row.get("domain") or {}).get("id") == domain_id
            ]
        else:
            if domain is None:
                domain = self.client.get(f"/v1/domains/{domain_id}")
            if component_type == "NSX_T_MANAGER":
                resources = [domain.get("nsxtCluster") or {}]
            else:
                resources = domain.get("vcenters") or []
        if len(resources) != 1:
            raise CommandExecutionError(
                f"Expected one {component_type} resource in domain {domain_id}"
            )
        resource = resources[0]
        field = "vipFqdn" if component_type == "NSX_T_MANAGER" else "fqdn"
        return resource, _id(resource.get(field), f"{component_type} {field}")

    def start_precheck(self, upgrade_id, domain_id, bundle_id, component_type, *, resource_id=None):
        component_type = _api_component(component_type)
        to_version = self._component_to_version(bundle_id, component_type)
        entry = {"resourceType": component_type, "resourceTargetVersion": to_version}
        rid = None
        if component_type not in {"HOST", "HCX"}:
            appliance, rid = self._appliance_resource(domain_id, component_type)
            if resource_id is not None and resource_id != rid:
                raise CommandExecutionError(
                    "Precheck appliance no longer matches the selected target"
                )
            identities = {rid, appliance.get("id")}
            identities.discard(None)
            entry["resourceId"] = rid
        q = self.client.post(
            "/v1/system/check-sets/queries",
            {
                "checkSetType": "UPGRADE",
                "domains": [{"domainId": domain_id, "resources": [entry]}],
            },
        )
        query_id = q.get("queryId")
        resources = q.get("resources") or []
        if not query_id or not resources:
            raise CommandExecutionError("Check-set query did not resolve target state")
        if rid is not None:
            resources = [
                r
                for r in resources
                if r.get("resourceType") == component_type and r.get("resourceId") in identities
            ]
            if len(resources) != 1:
                raise CommandExecutionError(
                    f"Check-set query did not return the selected {component_type} resource"
                )
        trigger_resources = []
        for resource in resources:
            checks = [
                {"checkSetId": c["checkSetId"]}
                for c in resource.get("checkSets", [])
                if c.get("checkSetId")
            ]
            if not resource.get("resourceId"):
                raise CommandExecutionError("Check-set query returned a resource without an id")
            selected = {
                k: resource[k]
                for k in ("resourceName", "resourceId", "resourceType", "domain")
                if k in resource
            }
            if checks:
                selected["checkSets"] = checks
            elif component_type == "SDDC_MANAGER":
                # Match the UI selection when the appliance has no check-set IDs.
                selected["checkSets"] = [{}]
            trigger_resources.append(selected)
        target_release = to_version
        if component_type == "SDDC_MANAGER":
            # LCM looks up the VCF release in the manifest using this field.
            release_parts, _ = _version(to_version)
            target_release = ".".join(map(str, release_parts))
        metadata = {
            "targetVersion": target_release,
            "resources": [
                {
                    "type": component_type,
                    "domainId": domain_id,
                    "targetVersion": to_version,
                    "id": resource["resourceId"],
                }
                for resource in trigger_resources
                if resource.get("resourceType") == component_type
            ],
        }
        payload = {
            "queryId": query_id,
            "resources": trigger_resources,
            "metadata": metadata,
        }
        # SDDC Manager upgrades cannot be drafted, so their precheck runs before any
        # upgrade exists and there is no upgradeId to attach.
        if upgrade_id:
            metadata["upgradeId"] = upgrade_id
            if component_type != "HOST":
                payload["contextVariables"] = {"upgradeId": upgrade_id}
        run = self.client.post("/v1/system/check-sets", payload)
        check_set_id = run.get("id")
        if not check_set_id:
            raise CommandExecutionError("Check-set trigger returned no id")
        return {
            "checkSetId": check_set_id,
            "queryId": query_id,
            "targetVersion": to_version,
            "response": run,
        }

    @staticmethod
    def _flatten_issues(node, out, resource_hint=None):
        if not isinstance(node, dict):
            return
        ctx = node.get("context") or {}
        if node.get("errorCode"):
            # Successful runs also carry an errorCode (e.g. ``...info``) with INFO severity.
            # A missing or unknown severity is treated as an error.
            severity = str(ctx.get("severity") or "ERROR").upper()
            if severity not in {"INFO", "WARNING"}:
                severity = "ERROR"
            if severity != "INFO":
                out.append(
                    {
                        "severity": severity,
                        "resource": resource_hint,
                        "validationName": ctx.get("validationName"),
                        "importanceLevel": ctx.get("importanceLevel"),
                        "validationStatus": ctx.get("validationStatus"),
                        "message": node.get("message"),
                        "remediationMessage": node.get("remediationMessage"),
                    }
                )
        notes = node.get("notifications")
        if notes:
            for n in notes:
                if n.get("severity") in {"ERROR", "WARNING"}:
                    out.append(
                        {
                            "severity": n.get("severity"),
                            "resource": resource_hint,
                            "validationName": ctx.get("validationName"),
                            "importanceLevel": ctx.get("importanceLevel"),
                            "validationStatus": ctx.get("validationStatus"),
                            "message": n.get("message"),
                            "remediationMessage": n.get("remediationMessage"),
                        }
                    )
        else:
            resource_hint = ctx.get("entityName") or ctx.get("description") or resource_hint
        for child in node.get("nestedErrors") or []:
            VcfUpgradeProvider._flatten_issues(child, out, resource_hint)

    def precheck_status(self, check_set_id):
        data = self.client.get(f"/v1/system/check-sets/{_id(check_set_id, 'check_set_id')}")
        vr = data.get("validationResult")
        status = str(data.get("status", "UNKNOWN")).upper()
        summaries = (data.get("presentedArtifactsMap") or {}).get("validation-domain-summary") or []
        if not isinstance(summaries, list) or (vr is not None and not isinstance(vr, dict)):
            raise CommandExecutionError("Malformed check-set validation result")
        issues = []
        if vr is not None:
            self._flatten_issues(vr, issues)
        failed = status in FAIL_PRECHECK
        failed = failed or any(i.get("severity") == "ERROR" for i in issues)
        failed = failed or any(
            (x.get("criticalGapsCount") or 0) > 0 or (x.get("errorValidationsCount") or 0) > 0
            for x in summaries
        )
        # A running response may already contain partial results. A terminal success
        # without a validation artifact is not evidence that the checks passed.
        success = status in SUCCESS_PRECHECK
        finished = failed or (success and vr is not None)
        if success and vr is None:
            failed = finished = True
        return {
            "checkSetId": check_set_id,
            "status": status,
            "isFinished": finished,
            "failed": failed,
            "issues": issues,
            "response": data,
        }

    def wait_precheck(self, check_set_id, timeout=7200, interval=60, fail_on_error=True):
        fail_on_error = boolean(fail_on_error)
        deadline, interval = poll_settings(timeout, interval)
        last = None
        while time.monotonic() < deadline:
            last = self.precheck_status(check_set_id)
            self.log.info(
                "VCF precheck %s status=%s finished=%s failed=%s issues=%s",
                check_set_id,
                last.get("status"),
                last.get("isFinished"),
                last.get("failed"),
                len(last.get("issues") or []),
            )
            if last.get("isFinished"):
                if last.get("failed") and fail_on_error:
                    detail = _precheck_issue_summary(last.get("issues"))
                    raise CommandExecutionError(f"VCF precheck {check_set_id} failed: {detail}")
                return last
            time.sleep(min(interval, max(0, deadline - time.monotonic())))
        raise CommandExecutionError(f"Timed out waiting for VCF precheck {check_set_id}")

    def validate_post_upgrade(
        self,
        domain_id,
        component_type,
        target_version=None,
        bundle_id=None,
        cluster_id=None,
        check_version=True,
    ):
        """Verify post-upgrade inventory against the bundle's component target where applicable.

        ``check_version=False`` skips only the version comparison, for an NSX management-plane-only
        upgrade: SDDC Manager's NSX cluster version is the system version, which NSX moves only at
        its final ``FINALIZE_UPGRADE`` step.
        """
        nsx_edge = _component(component_type) == "NSX_EDGE"
        edge_cluster_id = cluster_id if nsx_edge else None
        component_type = _api_component(component_type)
        domain = self.client.get(f"/v1/domains/{_id(domain_id, 'domain_id')}")
        if nsx_edge:
            # GLCM verifies the Edge build in the scoped upgrade. The bundle exposes
            # the NSX Manager target, which can have a different build number.
            expected = None
            check_version = False
        else:
            expected = (
                self._component_to_version(bundle_id, component_type)
                if bundle_id
                else target_version
            )
            if not expected:
                raise CommandExecutionError(
                    "A component target version is required for postvalidation"
                )
        if component_type == "SDDC_MANAGER":
            items = [
                x
                for x in self.client.elements("/v1/sddc-managers")
                if (x.get("domain") or {}).get("id") == domain_id
            ]
        elif component_type == "HCX":
            # No SDDC Manager inventory endpoint is known for HCX: check only domain health.
            items = [domain]
            check_version = False
        elif edge_cluster_id is not None:
            items = [self.resolve_edge_cluster(domain_id, cluster_id=edge_cluster_id)]
        elif nsx_edge:
            items = self._edge_clusters(domain_id)
        elif component_type == "NSX_T_MANAGER":
            rid = _id((domain.get("nsxtCluster") or {}).get("id"), "NSX cluster id")
            items = [self.client.get(f"/v1/nsxt-clusters/{rid}")]
        elif component_type == "VCENTER":
            items = [
                self.client.get(f"/v1/vcenters/{_id(x.get('id'), 'vCenter id')}")
                for x in domain.get("vcenters", [])
            ]
        else:
            cluster = self.client.get(f"/v1/clusters/{_id(cluster_id, 'cluster_id')}")
            if (cluster.get("domain") or {}).get("id") != domain_id:
                raise CommandExecutionError("HOST cluster does not belong to the selected domain")
            items = [
                self.client.get(f"/v1/hosts/{_id(x.get('id'), 'host id')}")
                for x in cluster.get("hosts", [])
            ]
        versions = [
            x.get("esxiVersion") if component_type == "HOST" else x.get("version") for x in items
        ]
        healthy = bool(items)
        if check_version:
            healthy = healthy and all(v and _version_match(expected, v) for v in versions)
        healthy = healthy and str(domain.get("status", "")).upper() == "ACTIVE"
        if nsx_edge:
            healthy = healthy and all(x.get("resourceHealth") == "UP" for x in items)
        elif component_type == "NSX_T_MANAGER":
            # SDDC Manager reports ACTIVE for a healthy NSX cluster; older builds said STABLE.
            healthy = healthy and all(
                str(x.get("status", "")).upper() in HEALTHY_NSX_CLUSTER for x in items
            )
        if component_type == "HOST":
            healthy = healthy and cluster.get("status") == "ACTIVE"
            healthy = healthy and all(x.get("configurationStatus") == "ACTIVE" for x in items)
        return {
            "healthy": healthy,
            "domainId": domain_id,
            "componentType": component_type,
            "domainStatus": domain.get("status"),
            "componentVersions": versions,
            "expectedVersion": expected,
            "versionChecked": bool(check_version),
            **({"edgeClusterId": edge_cluster_id} if edge_cluster_id is not None else {}),
        }

    def wait_upgrade(self, upgrade_id, timeout=43200, interval=60, tolerate_unreachable=True):
        deadline, interval = poll_settings(timeout, interval)
        last = None
        transient = 0
        while time.monotonic() < deadline:
            try:
                last = self.upgrade_status(upgrade_id)
                st = str(last.get("status", "UNKNOWN")).upper()
                transient = 0
                self.log.info("VCF upgrade %s status=%s", upgrade_id, st)
                if st in SUCCESS_UPGRADE:
                    resource_statuses = [
                        str(r.get("status", "")).upper()
                        for r in last.get("resourceUpgradeSpecs", [])
                    ]
                    if any(
                        status and status not in SUCCESS_UPGRADE for status in resource_statuses
                    ):
                        raise CommandExecutionError("Upgrade resources have not all succeeded")
                    return {
                        "upgradeId": upgrade_id,
                        "upgradeStatus": st,
                        "changed": True,
                        "response": last,
                    }
                if st in FAIL_UPGRADE:
                    raise CommandExecutionError(f"VCF upgrade {upgrade_id} ended with {st}")
            except (SddcConnectionError, SddcHttpError) as exc:
                if isinstance(exc, SddcHttpError) and exc.status_code not in TRANSIENT_HTTP:
                    raise
                if not boolean(tolerate_unreachable):
                    raise
                transient += 1
                self.log.warning("VCF status temporarily unreachable (attempt %s)", transient)
            time.sleep(min(interval, max(0, deadline - time.monotonic())))
        raise CommandExecutionError(f"Timed out waiting for VCF upgrade {upgrade_id}")


def get_provider(opts, profile=None):
    """Use the same connection pillar/profile resolution as other SDDC clients."""
    from saltext.vcf.utils import sddc

    root = opts.get("pillar", {}).get("saltext.vcf") or opts.get("saltext.vcf") or {}
    if profile and "sddc_manager" not in root.get("profiles", {}).get(profile, {}):
        raise CommandExecutionError("Unknown SDDC Manager profile")
    cfg = sddc.get_config(opts, profile=profile)
    connection = root.get("sddc_manager", {})
    if profile:
        connection = root.get("profiles", {}).get(profile, {}).get("sddc_manager", connection)
    cfg.update(
        {key: connection[key] for key in ("protocol", "port", "timeout") if key in connection}
    )
    return VcfUpgradeProvider(**cfg)
