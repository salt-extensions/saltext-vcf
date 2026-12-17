"""SDDC Manager upgrade API behaviour for each supported manager version."""

from abc import ABC
from abc import abstractmethod

from saltext.vcf.utils.vcf_upgrade_transport import CommandExecutionError
from saltext.vcf.utils.vcf_upgrade_transport import boolean


class UpgradeApi(ABC):
    """Upgrade API behaviour that changes between SDDC Manager versions.

    Each version class implements all methods. Version classes do not share code.
    """

    @property
    @abstractmethod
    def vcenter_draft_mode(self):
        """Return the default vCenter draft_mode. None selects a draft."""

    @abstractmethod
    def host_vsan_hcl_options(self, silence):
        """Encode an explicitly requested vSAN HCL alarm setting for HOST upgrades."""

    @abstractmethod
    def nsx_upgrade_spec(
        self, fqdn, *, edge, mp, datapath, edge_only, host_parallel, edge_parallel
    ):
        """Return the NSX upgrade input spec. ``edge`` selects the Edge phase."""

    @abstractmethod
    def nsx_phase_matches(self, upgrade_id, nsx, component_type, options):
        """Return whether a recovered NSX upgrade runs the requested phase."""

    @abstractmethod
    def edge_upgrade_completed(self, nsx):
        """Return whether a successful NSX upgrade included the Edge phase."""


class UpgradeApi90(UpgradeApi):
    """SDDC Manager 9.0.

    The 9.0 NSX options have no isMpUpgrade and isDatapathApplianceUpgrade
    flags. isEdgeOnlyUpgrade selects the Edge phase, and an empty Edge cluster
    selection keeps the Edge clusters out of the NSX Manager phase.
    """

    # SDDC Manager 9.0 rejects vCenter drafts.
    vcenter_draft_mode = False

    def host_vsan_hcl_options(self, silence):
        raise CommandExecutionError(
            "esx_silence_vsan_hcl_during_upgrade is unsupported by SDDC Manager 9.0"
        )

    def nsx_upgrade_spec(
        self, fqdn, *, edge, mp, datapath, edge_only, host_parallel, edge_parallel
    ):
        if not edge and (not mp or edge_only):
            raise CommandExecutionError(
                "SDDC Manager 9.0 upgrades NSX Edges without the management plane "
                "only through the NSX_EDGE component"
            )
        spec = {
            "nsxtId": fqdn,
            "nsxtUpgradeOptions": {
                "isEdgeOnlyUpgrade": edge,
                "isHostClustersUpgradeParallel": host_parallel,
                "isEdgeClustersUpgradeParallel": edge_parallel,
            },
        }
        if not datapath:
            spec["nsxtEdgeClusterUpgradeSpecs"] = []
        return spec

    def nsx_phase_matches(self, upgrade_id, nsx, component_type, options):
        phase = nsx.get("nsxtUpgradeOptions") or {}
        edge = component_type == "NSX_EDGE"
        if (
            "isMpUpgrade" in phase
            or "isDatapathApplianceUpgrade" in phase
            or not isinstance(phase.get("isEdgeOnlyUpgrade"), bool)
        ):
            raise CommandExecutionError(f"Cannot confirm NSX phase for upgrade {upgrade_id}")
        if phase["isEdgeOnlyUpgrade"] != edge:
            return False
        if (
            phase.get("isHostClustersUpgradeParallel")
            is boolean(options.get("nsx_host_clusters_upgrade_parallel", False))
            and phase.get("isEdgeClustersUpgradeParallel")
            is boolean(options.get("nsx_edge_clusters_upgrade_parallel", False))
            and not nsx.get("nsxtEdgeClusterUpgradeSpecs")
            and not nsx.get("nsxtHostClusterUpgradeSpecs")
        ):
            return True
        raise CommandExecutionError(f"Cannot confirm NSX phase for upgrade {upgrade_id}")

    def edge_upgrade_completed(self, nsx):
        options = nsx.get("nsxtUpgradeOptions") or {}
        return options.get("isEdgeOnlyUpgrade") is True and not nsx.get(
            "nsxtEdgeClusterUpgradeSpecs"
        )


class UpgradeApi91(UpgradeApi):
    """SDDC Manager 9.1."""

    vcenter_draft_mode = None

    def host_vsan_hcl_options(self, silence):
        return {"silenceVsanHclDuringUpgrade": boolean(silence)}

    def nsx_upgrade_spec(
        self, fqdn, *, edge, mp, datapath, edge_only, host_parallel, edge_parallel
    ):
        return {
            "nsxtId": fqdn,
            "nsxtUpgradeOptions": {
                "isMpUpgrade": mp,
                "isDatapathApplianceUpgrade": datapath,
                "isEdgeOnlyUpgrade": edge_only,
                "isHostClustersUpgradeParallel": host_parallel,
                "isEdgeClustersUpgradeParallel": edge_parallel,
            },
        }

    def nsx_phase_matches(self, upgrade_id, nsx, component_type, options):
        phase = nsx.get("nsxtUpgradeOptions") or {}
        expected = {
            "isMpUpgrade": component_type != "NSX_EDGE"
            and boolean(options.get("nsx_mp_upgrade", True)),
            "isDatapathApplianceUpgrade": component_type == "NSX_EDGE"
            or boolean(options.get("nsx_datapath_appliance_upgrade", False)),
            "isEdgeOnlyUpgrade": component_type != "NSX_EDGE"
            and boolean(options.get("nsx_edge_only_upgrade", False)),
        }
        if not all(isinstance(phase.get(k), bool) for k in expected):
            raise CommandExecutionError(f"Cannot confirm NSX phase for upgrade {upgrade_id}")
        return not (
            any(phase[k] != v for k, v in expected.items())
            or nsx.get("nsxtEdgeClusterUpgradeSpecs")
            or nsx.get("nsxtHostClusterUpgradeSpecs")
        )

    def edge_upgrade_completed(self, nsx):
        options = nsx.get("nsxtUpgradeOptions") or {}
        return (
            options.get("isDatapathApplianceUpgrade") is True
            and options.get("isEdgeOnlyUpgrade") is not True
            and not nsx.get("nsxtEdgeClusterUpgradeSpecs")
        )


VERSIONS = {(9, 0): UpgradeApi90, (9, 1): UpgradeApi91}


def for_version(version):
    """Return the API for a (major, minor) version; other versions use the newest one."""
    return (VERSIONS.get(tuple(version[:2])) or VERSIONS[max(VERSIONS)])()
