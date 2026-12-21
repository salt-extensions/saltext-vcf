"""Interpret SDDC Manager's release, upgrade and resource views for one request."""

from dataclasses import dataclass

from saltext.vcf.utils.vcf_upgrade_transport import CommandExecutionError


@dataclass(frozen=True)
class Assessment:
    status: str
    source: str

    def check(self, component, domain, bundle, *, direct=False):
        if self.status in {"BLOCKED", "PENDING", "IN_PROGRESS"} or (
            direct and self.status != "AVAILABLE"
        ):
            raise CommandExecutionError(
                f"{component} bundle {bundle} in domain {domain}: {self.status} from {self.source}"
            )


def _unique(rows, source):
    if len(rows) > 1:
        raise CommandExecutionError(f"Ambiguous upgrade applicability from {source}")
    return rows[0] if rows else {}


def _manager(client, bundle_id, *, completed):
    path = "/v1/sddc-manager/upgradables"
    row = _unique(
        [
            row
            for row in client.elements(path)
            if (row.get("sddcManagerBundle") or {}).get("id") == bundle_id
        ],
        path,
    )
    if not row:
        return Assessment("COMPLETED" if completed else "DEFERRED", path)
    status = row.get("applicabilityStatus")
    if (
        row.get("errors")
        or status == "NOT_APPLICABLE"
        or row.get("compatibilityStatus") == "INCOMPATIBLE"
    ):
        codes = [
            error.get("errorCode") or error.get("messageKey") for error in row.get("errors") or []
        ]
        return Assessment("BLOCKED", f"{path} {status} errors={codes}")
    if status in {"SCHEDULED", "IN_PROGRESS"}:
        return Assessment("IN_PROGRESS", path)
    if status != "APPLICABLE":
        raise CommandExecutionError(f"Unknown SDDC Manager applicability {status}")
    return Assessment("AVAILABLE", path)


def _preview(client, domain, bundle_id):
    path = "/v1/upgrades/preview"
    preview = client.get(path, {"bundleId": bundle_id, "domainId": domain})
    items = preview.get("upgradeItems")
    if (
        (preview.get("bundle") or {}).get("id") != bundle_id
        or (preview.get("domain") or {}).get("id") != domain
        or not isinstance(items, list)
        or any(
            not isinstance(item, dict)
            or not item.get("resourceId")
            or not item.get("bundleComponentType")
            for item in items
        )
    ):
        raise CommandExecutionError(
            f"Invalid or mismatched upgrade preview for {domain}/{bundle_id}"
        )
    return items


def _host_work_remaining(client, domain, bundle_id, cluster_id):
    items = _preview(client, domain, bundle_id)
    cluster = client.get(f"/v1/clusters/{cluster_id}")
    hosts = {host.get("id") for host in cluster.get("hosts") or []}
    if (
        cluster.get("id", cluster_id) != cluster_id
        or (cluster.get("domain") or {}).get("id") != domain
        or not hosts
        or not all(hosts)
        or cluster.get("status") != "ACTIVE"
    ):
        raise CommandExecutionError(
            f"Cannot verify upgrade preview membership for cluster {cluster_id}"
        )
    return any(
        item["bundleComponentType"] == "ESX_HOST" and item["resourceId"] in hosts for item in items
    )


def _nsx(client, domain, bundle_id, groups, *, edge_cluster_id=None):
    path = f"/v1/upgradables/domains/{domain}/nsxt"
    data = client.get(path, {"bundleId": bundle_id})
    if data.get("domainId") not in (None, domain) or data.get("bundleId") not in (None, bundle_id):
        raise CommandExecutionError(f"Mismatched NSX upgrade resources for {domain}/{bundle_id}")
    resources = []
    for group in groups:
        if edge_cluster_id is not None and group != "nsxtEdgeClusters":
            continue
        value = data.get(group)
        if group == "nsxtFinalize" and value is None:
            continue
        if group in {"nsxtHostClusters", "nsxtEdgeClusters"}:
            if not isinstance(value, list):
                return Assessment("DEFERRED", path)
            if any(not isinstance(resource, dict) or not resource.get("id") for resource in value):
                raise CommandExecutionError(f"Invalid {group} in {path}")
            if edge_cluster_id is not None:
                value = [resource for resource in value if resource["id"] == edge_cluster_id]
                if len(value) != 1:
                    raise CommandExecutionError(
                        f"Cannot verify NSX Edge cluster {edge_cluster_id} in {path}"
                    )
            resources.extend(value)
        else:
            resources.append(value)
    if not resources or not all(resources):
        return Assessment("DEFERRED", path)
    if edge_cluster_id is None and data.get("nsxtUpgradeCoordinator"):
        resources.append(data["nsxtUpgradeCoordinator"])
    statuses = {resource.get("upgradeStatus") for resource in resources}
    if not statuses <= {"AVAILABLE", "COMPLETED", "SCHEDULED", "INPROGRESS", "ERROR"}:
        raise CommandExecutionError(f"Invalid resource upgrade status from {path}")
    if "ERROR" in statuses:
        return Assessment("BLOCKED", path)
    if statuses & {"SCHEDULED", "INPROGRESS"}:
        return Assessment("IN_PROGRESS", path)
    return Assessment("AVAILABLE" if "AVAILABLE" in statuses else "COMPLETED", path)


def assess(provider, component, domain, bundle, options, *, completed=False):
    """Check current applicability independently of the local inventory version."""
    client = provider.client
    bid = bundle["id"]
    downloaded = bundle.get("downloadStatus") == "SUCCESSFUL"
    if component == "SDDC_MANAGER":
        return _manager(client, bid, completed=completed)

    nsx = component in {"NSX_EDGE", "NSX_T_MANAGER"}
    groups = provider.api.nsx_resources(component, options) if nsx else ()
    expected = component
    if nsx:
        expected = "NSX_T_DATAPLANE" if "nsxtFinalize" in groups else "NSX_T_MANAGER"
    path = f"/v1/bundles/domains/{domain}"
    row = _unique(
        [
            row
            for row in client.elements(path)
            if row.get("id") == bid
            and any(c.get("type") == expected for c in row.get("components") or [])
        ],
        path,
    )
    status = row.get("applicabilityStatus")
    if row and not isinstance(row.get("isPartiallyUpgraded", False), bool):
        raise CommandExecutionError(f"Invalid partial upgrade flag from {path}")
    if row and status not in {
        "SUCCESS",
        "NOT_NEEDED",
        "AVAILABLE",
        "PENDING",
        "IN_PROGRESS",
        "FAILED",
    }:
        raise CommandExecutionError(f"Unknown bundle applicability {status} from {path}")
    if status in {"PENDING", "IN_PROGRESS"}:
        return Assessment(status, path)

    system = "/v1/system/upgradables"
    available = False
    empty_host_pending = False
    for item in client.elements(system):
        resource = item.get("resource") or {}
        if resource.get("type") != "DOMAIN" or resource.get("resourceId") != domain:
            continue
        if item.get("bundleId") not in {None, bid}:
            continue
        types = {c.get("type") for c in item.get("softwareComponents") or []}
        if types and expected not in types and not (expected == "HOST" and "ESX_HOST" in types):
            continue
        if item.get("errors") or item.get("status") in {"ERROR", "BLOCKED", "FAILED"}:
            errors = [error.get("errorCode") for error in item.get("errors") or []]
            return Assessment("BLOCKED", f"{system} errors={errors}")
        if item.get("bundleId") == bid:
            if (
                component == "HOST"
                and downloaded
                and item.get("status") == "PENDING"
                and item.get("softwareComponents") == []
            ):
                empty_host_pending = True
                continue
            if item.get("status") in {"PENDING", "SCHEDULED", "IN_PROGRESS"}:
                return Assessment("PENDING", system)
            available |= item.get("status") == "AVAILABLE"
    terminal = status in {"SUCCESS", "NOT_NEEDED"} and row.get("isPartiallyUpgraded") is not True
    if nsx:
        return _nsx(
            client,
            domain,
            bid,
            groups,
            edge_cluster_id=options.get("cluster_id") if component == "NSX_EDGE" else None,
        )
    if component == "HOST":
        if not downloaded:
            return Assessment("DEFERRED", "/v1/upgrades/preview requires a downloaded bundle")
        if _host_work_remaining(client, domain, bid, options["cluster_id"]):
            return (
                Assessment("PENDING", system)
                if empty_host_pending
                else Assessment("AVAILABLE", "/v1/upgrades/preview")
            )
        if completed:
            return Assessment("COMPLETED", "/v1/upgrades/preview")
        source = system if empty_host_pending else "/v1/upgrades/preview"
        return Assessment("DEFERRED", f"{source}: HOST personality requires draft validation")
    if available or status == "AVAILABLE":
        return Assessment("AVAILABLE", system if available else path)
    if terminal:
        return Assessment("COMPLETED", path)
    return Assessment("DEFERRED", path)
