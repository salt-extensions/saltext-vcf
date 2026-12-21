"""VCF upgrades through SDDC Manager. Configure ``saltext.vcf:sddc_manager`` and ``saltext.vcf:vcf_upgrade`` pillar."""

import logging
import re
from functools import partial

import requests

from saltext.vcf.clients import cluster_config_software
from saltext.vcf.clients import esxi_vlcm
from saltext.vcf.clients.vcf_upgrade import _component
from saltext.vcf.clients.vcf_upgrade import _id
from saltext.vcf.clients.vcf_upgrade import _version
from saltext.vcf.clients.vcf_upgrade import validate_schedule
from saltext.vcf.clients.vcf_upgrade import validate_target_version
from saltext.vcf.utils import vcenter
from saltext.vcf.utils.vcf_upgrade_orchestrator import VcfUpgradeOrchestrator
from saltext.vcf.utils.vcf_upgrade_orchestrator import layer_options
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


def _selected(value, fallback):
    return fallback if value is None else value


def _domain_selector(cfg, domain_id, domain_name):
    if domain_id is None and domain_name is None:
        return {"domain_id": cfg.get("domain_id"), "domain_name": cfg.get("domain_name")}
    return {"domain_id": domain_id, "domain_name": domain_name}


def _schedule(schedule, timestamp, cfg):
    if schedule is None and timestamp is None:
        return cfg.get("schedule_for_later"), cfg.get("scheduled_timestamp")
    return schedule, timestamp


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
    target_release, target_build_number = _esx_release_and_build(target)
    if requested is not None:
        if not isinstance(requested, str) or not requested.strip():
            raise CommandExecutionError("esx_version must be a vCenter depot version string")
        release, build = _esx_release_and_build(requested)
        if (
            not build
            or release != target_release
            or (target_build_number and build != target_build_number)
        ):
            raise CommandExecutionError(
                "esx_version must match the selected HOST bundle's ESXi build"
            )
        return requested

    if not target_build_number:
        raise CommandExecutionError(
            f"HOST bundle ESXi version {target} has no build number; set esx_version explicitly"
        )
    matches = set()
    for image in esxi_vlcm.depot_base_images(__opts__, profile=profile):
        version = image.get("version")
        if not isinstance(version, str):
            continue
        try:
            if _esx_release_and_build(version) == (target_release, target_build_number):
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
    current = esxi_vlcm.base_image_get(__opts__, cluster_mor, profile=profile)
    if current.get("version") == version:
        return provider.import_host_personality(image_name, vcenter_id, cluster_id)
    if cluster_config_software.drafts_list(__opts__, cluster_mor, profile=profile):
        raise CommandExecutionError(
            f"Resolve existing vCenter image drafts for cluster {cluster_id}"
        )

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


def _orch(**kwargs):
    return VcfUpgradeOrchestrator(
        _provider(**kwargs),
        log,
        cachedir=__opts__.get("cachedir", "/var/cache/salt/minion"),
    )


def get_domain_release(domain_id=None, *, domain_name=None, **kwargs):
    """Read the domain release target currently saved in SDDC Manager.

    CLI Example:

    .. code-block:: bash

        salt-call vcf_upgrade.get_domain_release domain_name=workload
    """
    provider = _provider(**kwargs)
    domain_id = provider.resolve_domain_id(**_domain_selector(_u(), domain_id, domain_name))
    return provider.domain_release(domain_id)


def reconcile_configuration(
    domain_id=None, *, domain_name=None, dry_run=False, timeout=None, poll_interval=None, **kwargs
):
    """Apply all applicable SDDC Manager configuration upgrades for a domain."""
    cfg = _u()
    life = cfg.get("lifecycle") or {}
    orch = _orch(**kwargs)
    dry_run = boolean(dry_run)
    with orch.manager_lock(read_only=dry_run):
        domain_id = orch.provider.resolve_domain_id(**_domain_selector(cfg, domain_id, domain_name))
        data = orch.provider.reconcile_configuration(
            domain_id,
            dry_run=dry_run,
            timeout=life.get("precheck_timeout_seconds", 7200) if timeout is None else timeout,
            interval=(
                life.get("poll_interval_seconds", 60) if poll_interval is None else poll_interval
            ),
        )
        if data.get("taskId"):
            comment = f"Configuration upgrades reconciled for domain {domain_id}"
        elif not data["changed"]:
            comment = f"No applicable configuration upgrades for domain {domain_id}"
        else:
            comment = f"Would reconcile configuration upgrades for domain {domain_id}"
        return orch.result(data["changed"], comment, **data)


def prepare_domain_release(
    target_release=None,
    domain_id=None,
    dry_run=False,
    *,
    domain_name=None,
    timeout=None,
    poll_interval=None,
    **kwargs,
):
    """Validate and save an explicit VCF release for one domain without upgrading it.

    CLI Example:

    .. code-block:: bash

        salt-call vcf_upgrade.prepare_domain_release target_release=9.0.0.0 domain_name=workload
    """
    cfg = _u()
    life = cfg.get("lifecycle") or {}
    orch = _orch(**kwargs)
    dry_run = boolean(dry_run)
    with orch.manager_lock(read_only=dry_run):
        domain_id = orch.provider.resolve_domain_id(**_domain_selector(cfg, domain_id, domain_name))
        data = orch.provider.prepare_domain_release(
            _selected(target_release, cfg.get("target_release")),
            domain_id,
            dry_run=dry_run,
            timeout=life.get("precheck_timeout_seconds", 7200) if timeout is None else timeout,
            interval=(
                life.get("poll_interval_seconds", 60) if poll_interval is None else poll_interval
            ),
        )
        return orch.result(
            data["changed"],
            (
                "Domain release would be prepared"
                if dry_run and data["changed"]
                else (
                    "Domain release prepared"
                    if data["changed"]
                    else "Domain release already selected"
                )
            ),
            **data,
        )


def list_target_versions(
    component_type=None,
    domain_id=None,
    current_version=None,
    min_bump=None,
    *,
    domain_name=None,
    **kwargs,
):
    """List release candidates; this is discovery, not upgrade-path approval.

    CLI Example:

    .. code-block:: bash

        salt-call vcf_upgrade.list_target_versions VCENTER
    """
    cfg = _u()
    return _provider(**kwargs).list_target_versions(
        component_type or cfg.get("component_type"),
        current_version=current_version,
        min_bump=min_bump or cfg.get("min_bump", "ANY"),
        **_domain_selector(cfg, domain_id, domain_name),
    )


def list_bundle_builds(release_version, component_type, image_type, **kwargs):
    """List exact builds for a release and component.

    CLI Example:

    .. code-block:: bash

        salt-call vcf_upgrade.list_bundle_builds 9.1.0.0 SDDC_MANAGER PATCH
    """
    return _provider(**kwargs).list_bundle_builds(release_version, component_type, image_type)


def download_bundle(
    component_type,
    target_version=None,
    wait=None,
    timeout=None,
    poll_interval=None,
    dry_run=False,
    *,
    image_type,
    **kwargs,
):
    """Download an explicit target bundle; avoid resubmitting active downloads.

    CLI Example:

    .. code-block:: bash

        salt-call vcf_upgrade.download_bundle SDDC_MANAGER image_type=PATCH
    """
    cfg = _u()
    life = cfg.get("lifecycle", {})
    orch = _orch(**kwargs)
    with orch.manager_lock(read_only=boolean(dry_run)):
        return orch.bundle_downloaded(
            component_type,
            validate_target_version(target_version),
            life.get("wait_for_bundle", True) if wait is None else wait,
            life.get("bundle_timeout_seconds", 14400) if timeout is None else timeout,
            life.get("poll_interval_seconds", 60) if poll_interval is None else poll_interval,
            dry_run,
            _sync_depot_enabled(cfg),
            image_type=image_type,
        )


def plan(
    component_type, target_version=None, domain_id=None, *, image_type, domain_name=None, **kwargs
):
    """Resolve a downloaded bundle and domain without submitting an upgrade.

    CLI Example:

    .. code-block:: bash

        salt-call vcf_upgrade.plan SDDC_MANAGER image_type=PATCH
    """
    cfg = _u()
    return _provider(**kwargs).plan(
        component_type,
        validate_target_version(target_version),
        image_type=image_type,
        **_domain_selector(cfg, domain_id, domain_name),
    )


def _single(
    component_type,
    target_version,
    domain_id,
    draft_mode,
    schedule_for_later,
    scheduled_timestamp,
    options,
    dry_run,
    create_only,
    kwargs,
    skip_inapplicable=False,
    stage="all",
    host_image=None,
    locked_orch=None,
    expected_upgrade_id=None,
    require_execution_approval=False,
    *,
    domain_name=None,
):
    cfg = _u()
    merged = layer_options(cfg.get("options"), options)
    if "personality_id" in merged or "personality_name" in merged:
        host_image = None
    schedule_for_later, scheduled_timestamp = _schedule(
        schedule_for_later, scheduled_timestamp, cfg
    )
    spec = {
        "type": _component(component_type),
        "target_version": validate_target_version(target_version),
        "options": merged,
        "draft_mode": cfg.get("draft_mode") if draft_mode is None else draft_mode,
        "schedule_for_later": schedule_for_later,
        "scheduled_timestamp": scheduled_timestamp,
        "skip_inapplicable": skip_inapplicable,
        "require_execution_approval": require_execution_approval,
    }
    if host_image is not None:
        spec["host_image"] = host_image
    orch = locked_orch or _orch(**kwargs)
    prepare_host_image = None
    if stage == "image":
        prepare_host_image = partial(_prepare_host_image, orch.provider, kwargs.get("profile"))
    sequence = orch._sequence if locked_orch else orch.sequence
    return sequence(
        [spec],
        lifecycle=cfg.get("lifecycle"),
        dry_run=dry_run,
        create_only=create_only,
        sync_depot=_sync_depot_enabled(cfg),
        stage=stage,
        prepare_host_image=prepare_host_image,
        expected_upgrade_id=expected_upgrade_id,
        **_domain_selector(cfg, domain_id, domain_name),
    )


def create_upgrade(
    component_type=None,
    target_version=None,
    domain_id=None,
    draft_mode=None,
    schedule_for_later=None,
    scheduled_timestamp=None,
    options=None,
    dry_run=False,
    *,
    domain_name=None,
    **kwargs,
):
    """Create a draft or submit an explicitly approved direct upgrade after prechecks."""
    return _single(
        component_type,
        target_version,
        domain_id,
        draft_mode,
        schedule_for_later,
        scheduled_timestamp,
        options,
        dry_run,
        True,
        kwargs,
        domain_name=domain_name,
    )


def execute_upgrade(
    upgrade_id,
    schedule_for_later=None,
    scheduled_timestamp=None,
    dry_run=False,
    *,
    component_type=None,
    target_version=None,
    domain_id=None,
    domain_name=None,
    options=None,
    **kwargs,
):
    """Verify and commit the selected draft after its correlated prechecks pass."""
    return _single(
        component_type,
        target_version,
        domain_id,
        None,
        schedule_for_later,
        scheduled_timestamp,
        options,
        dry_run,
        False,
        kwargs,
        stage="execute",
        expected_upgrade_id=upgrade_id,
        domain_name=domain_name,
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
    dry_run=False,
    skip_inapplicable=False,
    stage="all",
    host_image=None,
    require_execution_approval=False,
    *,
    domain_name=None,
    **kwargs,
):
    """Run/resume one component through download, precheck, execution and verification.

    ``stage`` runs one step only: ``image`` (create and import the HOST image),
    ``validate`` (refreshes the online catalog if enabled), ``precheck`` (bundle, draft and
    prechecks; never starts the upgrade), ``upgrade`` (execute and wait) or ``report``
    (post-upgrade verification). Each step discovers progress from SDDC Manager.

    SDDC Manager determines whether the requested upgrade is complete. Enable
    ``skip_inapplicable`` to skip absent components. Deployed components require a matching PATCH bundle.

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
        dry_run,
        False,
        kwargs,
        skip_inapplicable,
        stage,
        host_image,
        require_execution_approval=require_execution_approval,
        domain_name=domain_name,
    )


def run_host_clusters(
    target_version=None,
    domain_id=None,
    draft_mode=None,
    schedule_for_later=None,
    scheduled_timestamp=None,
    options=None,
    host_image=None,
    dry_run=False,
    *,
    domain_name=None,
    **kwargs,
):
    """Discover a domain's clusters and run the HOST upgrade for each one in order."""
    cfg = _u()
    orch = _orch(**kwargs)
    with orch.manager_lock(read_only=boolean(dry_run)):
        provider = orch.provider
        domain_id = provider.resolve_domain_id(**_domain_selector(cfg, domain_id, domain_name))
        validate_target_version(target_version)
        schedule_for_later, scheduled_timestamp = _schedule(
            schedule_for_later, scheduled_timestamp, cfg
        )
        validate_schedule(schedule_for_later, scheduled_timestamp, required=True)
        provider.resolve_upgrade_resource(domain_id, "HOST")
        clusters = provider.client.elements("/v1/clusters", {"domainId": domain_id})
        cluster_ids = sorted({_id(cluster.get("id"), "cluster_id") for cluster in clusters})
        if not cluster_ids:
            return VcfUpgradeOrchestrator.result(
                False, f"No clusters to upgrade in domain {domain_id}", clusters=[]
            )

        image_options = layer_options(cfg.get("options"), options)
        use_existing = "personality_id" in image_options or "personality_name" in image_options
        image_settings = (
            None if use_existing else ({"esx_version": None} if host_image is None else host_image)
        )
        preflight = [
            {
                "name": f"HOST:{cluster_id}",
                "type": "HOST",
                "target_version": validate_target_version(target_version),
                "draft_mode": _selected(draft_mode, cfg.get("draft_mode")),
                "schedule_for_later": schedule_for_later,
                "scheduled_timestamp": scheduled_timestamp,
                "options": {**image_options, "cluster_id": cluster_id},
                **({"host_image": image_settings} if image_settings is not None else {}),
                "skip_inapplicable": True,
                "require_execution_approval": True,
            }
            for cluster_id in cluster_ids
        ]
        orch._sequence(
            preflight,
            domain_id=domain_id,
            lifecycle=cfg.get("lifecycle"),
            dry_run=dry_run,
            sync_depot=_sync_depot_enabled(cfg),
            stage="validate",
        )
        results = []
        skipped = []
        for cluster_id in cluster_ids:
            log.info(
                "Processing HOST upgrade for cluster %s in domain %s",
                cluster_id,
                domain_id,
            )
            args = {
                "component_type": "HOST",
                "target_version": target_version,
                "domain_id": domain_id,
                "draft_mode": draft_mode,
                "schedule_for_later": schedule_for_later,
                "scheduled_timestamp": scheduled_timestamp,
                "options": dict(options or {}, cluster_id=cluster_id),
                "host_image": image_settings,
                "dry_run": dry_run,
                "skip_inapplicable": True,
                "kwargs": kwargs,
                "create_only": False,
                "locked_orch": orch,
            }
            if use_existing:
                upgrade = _single(stage="all", **args)
                reason = upgrade["data"]["sequence"][0].get("reason")
                if reason:
                    skipped.append(f"{cluster_id} ({reason})")
                results.append(
                    {"clusterId": cluster_id, "upgrade": upgrade, "changed": upgrade["changed"]}
                )
                continue
            image = _single(stage="image", **args)
            result = {
                "clusterId": cluster_id,
                "image": image,
                "changed": image["changed"],
            }
            reason = image["data"]["sequence"][0].get("reason")
            if reason:
                skipped.append(f"{cluster_id} ({reason})")
            else:
                upgrade = _single(stage="all", **args)
                result.update(upgrade=upgrade, changed=image["changed"] or upgrade["changed"])
            results.append(result)

        changed = any(result["changed"] for result in results)
        comment = f"HOST upgrades checked for {len(results)} clusters in domain {domain_id}"
        if skipped:
            comment += ". Skipped " + ", ".join(skipped)
        return VcfUpgradeOrchestrator.result(changed, comment, clusters=results)


def start_precheck(
    upgrade_id, domain_id=None, bundle_id=None, component_type=None, *, domain_name=None, **kwargs
):
    """Query and trigger the selected upgrade checks.

    CLI Example:

    .. code-block:: bash

        salt-call vcf_upgrade.start_precheck UPGRADE_ID DOMAIN_ID BUNDLE_ID VCENTER
    """
    orch = _orch(**kwargs)
    with orch.manager_lock():
        domain_id = orch.provider.resolve_domain_id(
            **_domain_selector(_u(), domain_id, domain_name)
        )
        return orch.provider.start_precheck(upgrade_id, domain_id, bundle_id, component_type)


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
    *,
    domain_id=None,
    dry_run=False,
    domain_name=None,
    **kwargs,
):
    """Run/resume an explicitly ordered component sequence.

    CLI Example:

    .. code-block:: bash

        salt-call vcf_upgrade.run_sequence
    """
    cfg = _u()
    sequence = components if components is not None else cfg.get("sequence")
    return _orch(**kwargs).sequence(
        sequence,
        lifecycle=cfg.get("lifecycle"),
        dry_run=dry_run,
        sync_depot=_sync_depot_enabled(cfg),
        **_domain_selector(cfg, domain_id, domain_name),
    )
