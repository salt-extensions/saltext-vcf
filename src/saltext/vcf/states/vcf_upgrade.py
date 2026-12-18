"""Declarative VCF upgrades with Salt test-mode semantics and persistent resume."""

import logging

from saltext.vcf.utils.vcf_upgrade_transport import boolean

log = logging.getLogger(__name__)
__virtualname__ = "vcf_upgrade"


def __virtual__():
    return __virtualname__


def _call(name, function, **kwargs):
    ret = {"name": name, "result": True, "changes": {}, "comment": ""}
    try:
        # Salt's global test flag takes precedence over any caller-supplied dry_run.
        requested = kwargs.pop("dry_run", False)
        dry_run = boolean(__opts__.get("test", False)) or boolean(requested)
        data = __salt__[function](dry_run=dry_run, **kwargs)
        ret["comment"] = data["comment"]
        if data.get("changed"):
            ret["changes"] = data.get("data", {})
            ret["result"] = None if dry_run else True
    # Salt states return execution failures to the state engine.
    except Exception as exc:  # pylint: disable=broad-exception-caught
        log.debug("VCF upgrade state failed (%s)", type(exc).__name__)
        ret["result"] = False
        ret["comment"] = str(exc)
    return ret


def bundle_downloaded(name, **kwargs):
    """Ensure a component bundle is downloaded."""
    return _call(name, "vcf_upgrade.download_bundle", **kwargs)


def domain_release_prepared(name, **kwargs):
    """Validate and select an explicit VCF release without starting upgrades."""
    return _call(name, "vcf_upgrade.prepare_domain_release", **kwargs)


def configuration_reconciled(name, **kwargs):
    """Ensure all applicable SDDC Manager configuration upgrades are applied."""
    return _call(name, "vcf_upgrade.reconcile_configuration", **kwargs)


def upgrade_created(name, **kwargs):
    """Create a draft or submit an explicitly approved direct upgrade after prechecks."""
    return _call(name, "vcf_upgrade.create_upgrade", **kwargs)


def upgrade_executed(name, upgrade_id, **kwargs):
    """Verify and execute the selected draft after its prechecks pass."""
    return _call(name, "vcf_upgrade.execute_upgrade", upgrade_id=upgrade_id, **kwargs)


def upgrade_monitored(name, upgrade_id, **kwargs):
    """Monitor without reporting a configuration change or blocking test mode."""
    ret = {"name": name, "result": True, "changes": {}, "comment": ""}
    if __opts__.get("test", False):
        ret.update(result=None, comment="Would monitor VCF upgrade completion")
        return ret
    try:
        data = __salt__["vcf_upgrade.wait_for_upgrade"](upgrade_id=upgrade_id, **kwargs)
        ret["comment"] = data["comment"]
    except Exception as exc:  # pylint: disable=broad-exception-caught
        ret.update(result=False, comment=str(exc))
    return ret


def upgraded(name, **kwargs):
    """Run/resume a single component with prechecks and inventory verification."""
    return _call(name, "vcf_upgrade.run", **kwargs)


def sequence_completed(name, **kwargs):
    """Run/resume an explicit component sequence."""
    return _call(name, "vcf_upgrade.run_sequence", **kwargs)


def host_image_imported(name, **kwargs):
    """Create the vCenter image and resolve the imported personality ID."""
    return _call(name, "vcf_upgrade.run", stage="image", **kwargs)


def host_clusters_upgraded(name, **kwargs):
    """Upgrade the clusters discovered in the selected domain."""
    return _call(name, "vcf_upgrade.run_host_clusters", **kwargs)


def component_validated(name, **kwargs):
    """Validate the component and refresh the online depot when enabled."""

    return _call(name, "vcf_upgrade.run", stage="validate", **kwargs)


def component_prechecked(name, **kwargs):
    """Download the bundle and run the prechecks; never starts the upgrade."""
    return _call(name, "vcf_upgrade.run", stage="precheck", **kwargs)


def component_upgraded(name, **kwargs):
    """Execute the upgrade (prechecks must have passed) and wait for it to finish."""
    return _call(name, "vcf_upgrade.run", stage="upgrade", **kwargs)


def component_reported(name, **kwargs):
    """Verify the component reached the target in the inventory."""
    return _call(name, "vcf_upgrade.run", stage="report", **kwargs)
