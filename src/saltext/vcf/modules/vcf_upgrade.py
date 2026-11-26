"""VCF upgrades through SDDC Manager. Configure ``saltext.vcf:sddc_manager`` and ``saltext.vcf:vcf_upgrade`` pillar."""

import logging
import re
from functools import partial
from urllib.parse import urlsplit

import requests

from saltext.vcf.clients import cluster_config_software
from saltext.vcf.clients import esxi_vlcm
from saltext.vcf.clients.vcf_upgrade import _id
from saltext.vcf.clients.vcf_upgrade import _version
from saltext.vcf.utils import vcenter
from saltext.vcf.utils.vcf_upgrade_orchestrator import VcfUpgradeOrchestrator
from saltext.vcf.utils.vcf_upgrade_transport import CommandExecutionError
from saltext.vcf.utils.vcf_upgrade_transport import boolean

log = logging.getLogger(__name__)
__virtualname__ = "vcf_upgrade"


def __virtual__():
    return __virtualname__


def _provider(profile=None, **kwargs):
    # salt/salt-call inject __pub_* call metadata into functions that accept **kwargs.
    kwargs = {k: v for k, v in kwargs.items() if not k.startswith("__pub_")}
    if kwargs:
        raise CommandExecutionError(
            f"Unsupported options: {sorted(kwargs)}; use sddc_manager pillar/profile"
        )
    from saltext.vcf.clients.vcf_upgrade import get_provider

    return get_provider(__opts__, profile=profile)


def _u():
    root = __opts__.get("pillar", {}).get("saltext.vcf") or __opts__.get("saltext.vcf") or {}
    return root.get("vcf_upgrade", {}) or {}


def _sync_depot_enabled(cfg):
    """Sync the online depot before bundle lookup unless ``depot:sync`` is false."""
    depot = cfg.get("depot") or {}
    return str(depot.get("type") or "").lower() == "online" and boolean(
        depot.get("sync", True), "depot:sync"
    )


def _esx_release_and_build(version):
    # vLCM uses release-update-patch metadata before the final build (e.g. 8.0.3-0.20.24022510).
    version = re.sub(r"(?<=-)\d+\.\d+\.(?=\d+$)", "0.0.", version)
    release, build = _version(version)
    return release[:3], build


def _host_image_version(requested, target, profile):
    target_release, target_build = _esx_release_and_build(target)
    if requested is not None:
        if not isinstance(requested, str) or not requested.strip():
            raise CommandExecutionError("esx_version must be a vCenter depot version string")
        release, build = _esx_release_and_build(requested)
        if not build or release != target_release or (target_build and build != target_build):
            raise CommandExecutionError(
                "esx_version must match the selected HOST bundle's ESXi build"
            )
        return requested

    if not target_build:
        raise CommandExecutionError(
            f"HOST bundle ESXi version {target} has no build number; set esx_version explicitly"
        )
    matches = set()
    for image in esxi_vlcm.depot_base_images(__opts__, profile=profile):
        version = image.get("version")
        if not isinstance(version, str):
            continue
        try:
            if _esx_release_and_build(version) == (target_release, target_build):
                matches.add(version)
        except CommandExecutionError:
            continue
    if target in matches:
        return target
    if len(matches) != 1:
        detail = ", ".join(sorted(matches)) if matches else "none"
        raise CommandExecutionError(
            f"Expected one vCenter depot base image for HOST bundle ESXi version {target}; "
            f"matches: {detail}"
        )
    return matches.pop()


def _create_host_image(provider, profile, cluster_id, cluster_mor, vcenter_id, image_name, version):
    draft = cluster_config_software.draft_create(__opts__, cluster_mor, profile=profile)
    try:
        cluster_config_software.draft_update_base_image(
            __opts__, cluster_mor, draft, version, profile=profile
        )
    except requests.RequestException:
        try:
            cluster_config_software.draft_delete(__opts__, cluster_mor, draft, profile=profile)
        except requests.RequestException:
            log.warning("Could not clean up vCenter image draft %s for %s", draft, cluster_mor)
        raise

    task = esxi_vlcm.draft_commit(
        __opts__,
        cluster_mor,
        draft,
        message=f"Configured image {image_name} ({version})",
        profile=profile,
    )
    result = esxi_vlcm.wait_for_task(__opts__, task, timeout=600, poll_interval=5, profile=profile)
    if result.get("synchronous"):
        raise CommandExecutionError("Could not confirm completion of the vCenter image commit task")
    return provider.import_host_personality(image_name, vcenter_id, cluster_id)


def _prepare_host_image(provider, profile, spec, bundle, image_name):
    cluster_id = _id(spec["options"]["cluster_id"], "cluster_id")
    cluster = provider.client.get(f"/v1/clusters/{cluster_id}")
    registered_vcenter = cluster.get("vcenter") or {}
    vc = vcenter.get_config(__opts__, profile=profile)
    if not all(vc[key] for key in ("host", "username", "password")):
        raise CommandExecutionError("Configure vCenter connection credentials for the HOST cluster")
    if vc["host"].rstrip(".").lower() != (registered_vcenter.get("fqdn") or "").rstrip(".").lower():
        raise CommandExecutionError("Configured vCenter host must match the HOST cluster's vCenter")
    target = provider._component_to_version(bundle["id"], "HOST")
    version = _host_image_version(spec["host_image"].get("esx_version"), target, profile)
    return partial(
        _create_host_image,
        provider,
        profile,
        cluster_id,
        _id(cluster.get("managedObjectReferenceId"), "vCenter cluster MoRef"),
        _id(registered_vcenter.get("id"), "vCenter inventory ID"),
        image_name,
        version,
    )


def _safe(value):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(value)).strip("._") or "unknown"


def _default_checkpoint(provider, component_type, target_build):
    """``<cachedir>/<host>-<component_type>-<target_build>.json`` for this upgrade."""
    cachedir = __opts__.get("cachedir", "/var/cache/salt/minion")
    if not (component_type and target_build):
        return cachedir + "/vcf-upgrade.json"
    host = urlsplit(provider.client.base_url).hostname
    name = "-".join(_safe(part) for part in (host, component_type, target_build))
    return f"{cachedir}/{name}.json"


def _orch(checkpoint_file=None, component_type=None, target_build=None, **kwargs):
    provider = _provider(**kwargs)
    path = (
        checkpoint_file
        or _u().get("checkpoint_file")
        or _default_checkpoint(provider, component_type, target_build)
    )
    return VcfUpgradeOrchestrator(provider, log, path)


def list_target_versions(
    component_type=None, domain_id=None, current_version=None, min_bump=None, **kwargs
):
    """List release candidates; this is discovery, not upgrade-path approval.

    CLI Example:

    .. code-block:: bash

        salt-call vcf_upgrade.list_target_versions
    """
    cfg = _u()
    return _provider(**kwargs).list_target_versions(
        component_type or cfg.get("component_type", "SDDC_MANAGER"),
        domain_id or cfg.get("domain_id"),
        current_version,
        min_bump or cfg.get("min_bump", "MAJOR_OR_MINOR"),
    )


def list_bundle_builds(release_version, component_type=None, **kwargs):
    """List exact builds for a release and component.

    CLI Example:

    .. code-block:: bash

        salt-call vcf_upgrade.list_bundle_builds 9.1.0.0
    """
    return _provider(**kwargs).list_bundle_builds(
        release_version, component_type or _u().get("component_type", "SDDC_MANAGER")
    )


def download_bundle(
    component_type=None,
    target_version=None,
    wait=None,
    timeout=None,
    poll_interval=None,
    dry_run=False,
    **kwargs,
):
    """Download an explicit target bundle; avoid resubmitting active downloads.

    CLI Example:

    .. code-block:: bash

        salt-call vcf_upgrade.download_bundle
    """
    cfg = _u()
    life = cfg.get("lifecycle", {})
    return _orch(**kwargs).bundle_downloaded(
        component_type or cfg.get("component_type", "SDDC_MANAGER"),
        target_version or cfg.get("target_build") or cfg.get("target_version"),
        life.get("wait_for_bundle", True) if wait is None else wait,
        life.get("bundle_timeout_seconds", 14400) if timeout is None else timeout,
        life.get("poll_interval_seconds", 60) if poll_interval is None else poll_interval,
        dry_run,
        _sync_depot_enabled(cfg),
    )


def plan(component_type=None, target_version=None, domain_id=None, **kwargs):
    """Resolve a downloaded bundle and domain without submitting an upgrade.

    CLI Example:

    .. code-block:: bash

        salt-call vcf_upgrade.plan
    """
    cfg = _u()
    return _provider(**kwargs).plan(
        component_type or cfg.get("component_type", "SDDC_MANAGER"),
        target_version or cfg.get("target_build") or cfg.get("target_version"),
        domain_id or cfg.get("domain_id"),
    )


def _single(
    component_type,
    target_version,
    domain_id,
    draft_mode,
    schedule_for_later,
    scheduled_timestamp,
    options,
    checkpoint_file,
    dry_run,
    create_only,
    kwargs,
    skip_inapplicable=False,
    stage="all",
    host_image=None,
):
    cfg = _u()
    merged = dict(cfg.get("options") or {})
    merged.update(options or {})
    if host_image is not None:
        merged.pop("personality_id", None)
    spec = {
        "type": component_type or cfg.get("component_type", "SDDC_MANAGER"),
        "options": merged,
        "draft_mode": cfg.get("draft_mode") if draft_mode is None else draft_mode,
        "schedule_for_later": (
            cfg.get("schedule_for_later", False)
            if schedule_for_later is None
            else schedule_for_later
        ),
        "scheduled_timestamp": scheduled_timestamp or cfg.get("scheduled_timestamp"),
        "skip_inapplicable": skip_inapplicable,
    }
    if host_image is not None:
        spec["host_image"] = host_image
    target = target_version or cfg.get("target_build") or cfg.get("target_version")
    label = str(spec["type"]).upper()
    if merged.get("cluster_id"):
        label += "-" + str(merged["cluster_id"])  # one checkpoint per HOST cluster
    # Without a target the newest depot bundle is used; name the checkpoint "latest".
    orch = _orch(checkpoint_file, label, target or "latest", **kwargs)
    prepare_host_image = None
    if stage == "image":
        prepare_host_image = partial(_prepare_host_image, orch.provider, kwargs.get("profile"))
    return orch.sequence(
        [spec],
        target,
        domain_id or cfg.get("domain_id"),
        cfg.get("lifecycle"),
        dry_run=dry_run,
        create_only=create_only,
        sync_depot=_sync_depot_enabled(cfg),
        stage=stage,
        prepare_host_image=prepare_host_image,
    )


def create_upgrade(
    component_type=None,
    target_version=None,
    domain_id=None,
    draft_mode=None,
    schedule_for_later=None,
    scheduled_timestamp=None,
    options=None,
    checkpoint_file=None,
    dry_run=False,
    **kwargs,
):
    """Ensure one checkpointed creation. Direct-mode SDDC Manager creation starts execution.

    CLI Example:

    .. code-block:: bash

        salt-call vcf_upgrade.create_upgrade
    """
    return _single(
        component_type,
        target_version,
        domain_id,
        draft_mode,
        schedule_for_later,
        scheduled_timestamp,
        options,
        checkpoint_file,
        dry_run,
        True,
        kwargs,
    )


def execute_upgrade(
    upgrade_id, schedule_for_later=None, scheduled_timestamp=None, dry_run=False, **kwargs
):
    """Commit a draft explicitly; whole workflows run prechecks before this step.

    CLI Example:

    .. code-block:: bash

        salt-call vcf_upgrade.execute_upgrade UPGRADE_ID
    """
    cfg = _u()
    return _orch(**kwargs).upgrade_executed(
        upgrade_id,
        cfg.get("schedule_for_later", False) if schedule_for_later is None else schedule_for_later,
        scheduled_timestamp or cfg.get("scheduled_timestamp"),
        dry_run,
    )


def get_upgrade_status(upgrade_id, **kwargs):
    """Read upgrade status without mutation.

    CLI Example:

    .. code-block:: bash

        salt-call vcf_upgrade.get_upgrade_status UPGRADE_ID
    """
    return _provider(**kwargs).upgrade_status(upgrade_id)


def wait_for_upgrade(upgrade_id, timeout=None, poll_interval=None, **kwargs):
    """Monitor an upgrade with bounded polling.

    CLI Example:

    .. code-block:: bash

        salt-call vcf_upgrade.wait_for_upgrade UPGRADE_ID
    """
    life = _u().get("lifecycle", {})
    return _orch(**kwargs).upgrade_monitored(
        upgrade_id,
        life.get("upgrade_timeout_seconds", 43200) if timeout is None else timeout,
        life.get("poll_interval_seconds", 60) if poll_interval is None else poll_interval,
    )


def run(
    component_type=None,
    target_version=None,
    domain_id=None,
    draft_mode=None,
    schedule_for_later=None,
    scheduled_timestamp=None,
    options=None,
    checkpoint_file=None,
    dry_run=False,
    skip_inapplicable=False,
    stage="all",
    host_image=None,
    **kwargs,
):
    """Run/resume one component through download, precheck, execution and verification.

    ``stage`` runs one step only: ``image`` (create and import the HOST image),
    ``validate`` (no changes), ``precheck`` (bundle, draft and
    prechecks; never starts the upgrade), ``upgrade`` (execute and wait) or ``report``
    (post-upgrade verification). Each step resumes from the checkpoint.

    With ``skip_inapplicable``, skip a component that is absent from the domain,
    is already at the target, or has no matching upgrade bundle in the depot.

    CLI Example:

    .. code-block:: bash

        salt-call vcf_upgrade.run
    """
    return _single(
        component_type,
        target_version,
        domain_id,
        draft_mode,
        schedule_for_later,
        scheduled_timestamp,
        options,
        checkpoint_file,
        dry_run,
        False,
        kwargs,
        skip_inapplicable,
        stage,
        host_image,
    )


def run_host_clusters(
    target_version=None,
    domain_id=None,
    draft_mode=None,
    schedule_for_later=None,
    scheduled_timestamp=None,
    options=None,
    checkpoint_file=None,
    host_image=None,
    dry_run=False,
    **kwargs,
):
    """Discover a domain's clusters and run the HOST upgrade for each one in order."""
    cfg = _u()
    provider = _provider(**kwargs)
    domain_id = _id(
        domain_id or cfg.get("domain_id") or provider.management_domain_id(), "domain_id"
    )
    clusters = provider.client.elements("/v1/clusters", {"domainId": domain_id})
    cluster_ids = sorted({_id(cluster.get("id"), "cluster_id") for cluster in clusters})
    if not cluster_ids:
        return VcfUpgradeOrchestrator.result(
            False, f"No clusters to upgrade in domain {domain_id}", clusters=[]
        )

    if not checkpoint_file and cfg.get("checkpoint_file"):
        checkpoint_file = f"{cfg['checkpoint_file']}.host"
    results = []
    skipped = []
    for cluster_id in cluster_ids:
        log.info("Processing HOST upgrade for cluster %s in domain %s", cluster_id, domain_id)
        args = {
            "component_type": "HOST",
            "target_version": target_version,
            "domain_id": domain_id,
            "draft_mode": draft_mode,
            "schedule_for_later": schedule_for_later,
            "scheduled_timestamp": scheduled_timestamp,
            "options": dict(options or {}, cluster_id=cluster_id),
            "checkpoint_file": f"{checkpoint_file}.{cluster_id}" if checkpoint_file else None,
            "host_image": host_image if host_image is not None else {"esx_version": None},
            "dry_run": dry_run,
            "skip_inapplicable": True,
            **kwargs,
        }
        image = run(stage="image", **args)
        result = {"clusterId": cluster_id, "image": image, "changed": image["changed"]}
        reason = image["data"]["sequence"][0].get("reason")
        if reason:
            skipped.append(f"{cluster_id} ({reason})")
        else:
            upgrade = run(stage="all", **args)
            result.update(upgrade=upgrade, changed=image["changed"] or upgrade["changed"])
        results.append(result)

    changed = any(result["changed"] for result in results)
    comment = f"HOST upgrades checked for {len(results)} clusters in domain {domain_id}"
    if skipped:
        comment += ". Skipped " + ", ".join(skipped)
    return VcfUpgradeOrchestrator.result(changed, comment, clusters=results)


def start_precheck(upgrade_id, domain_id, bundle_id, component_type, **kwargs):
    """Query and trigger the selected upgrade checks.

    CLI Example:

    .. code-block:: bash

        salt-call vcf_upgrade.start_precheck UPGRADE_ID DOMAIN_ID BUNDLE_ID VCENTER
    """
    return _provider(**kwargs).start_precheck(upgrade_id, domain_id, bundle_id, component_type)


def get_precheck_status(check_set_id, **kwargs):
    """Read check-set status and validation findings.

    CLI Example:

    .. code-block:: bash

        salt-call vcf_upgrade.get_precheck_status CHECK_SET_ID
    """
    return _provider(**kwargs).precheck_status(check_set_id)


def wait_for_precheck(check_set_id, timeout=7200, poll_interval=60, fail_on_error=True, **kwargs):
    """Wait for validation evidence and reject failures by default.

    CLI Example:

    .. code-block:: bash

        salt-call vcf_upgrade.wait_for_precheck CHECK_SET_ID
    """
    return _provider(**kwargs).wait_precheck(check_set_id, timeout, poll_interval, fail_on_error)


def run_sequence(
    components=None,
    target_version=None,
    domain_id=None,
    checkpoint_file=None,
    reset_checkpoint=False,
    dry_run=False,
    **kwargs,
):
    """Run/resume an explicitly ordered component sequence.

    CLI Example:

    .. code-block:: bash

        salt-call vcf_upgrade.run_sequence
    """
    cfg = _u()
    sequence = components if components is not None else cfg.get("sequence")
    target = target_version or cfg.get("target_build") or cfg.get("target_version")
    types = "+".join(
        str(item if isinstance(item, str) else item.get("type", "")).upper()
        for item in sequence or []
    )
    return _orch(checkpoint_file, types, target, **kwargs).sequence(
        sequence,
        target,
        domain_id or cfg.get("domain_id"),
        cfg.get("lifecycle"),
        dry_run,
        reset_checkpoint,
        sync_depot=_sync_depot_enabled(cfg),
    )
