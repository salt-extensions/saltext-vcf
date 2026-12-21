"""SDDC Manager upgrade API behaviour for each supported manager version."""

from abc import ABC
from abc import abstractmethod

from saltext.vcf.utils.vcf_upgrade_transport import CommandExecutionError
from saltext.vcf.utils.vcf_upgrade_transport import boolean


def _edge_scope_matches(nsx, options):
    selected = nsx.get("nsxtEdgeClusterUpgradeSpecs") or []
    wanted = options.get("cluster_id")
    if wanted is None:
        return not selected
    return (
        isinstance(selected, list)
        and len(selected) == 1
        and isinstance(selected[0], dict)
        and selected[0].get("edgeClusterId") == wanted
    )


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
    def nsx_resources(self, component, options):
        """Return requested NSX resource groups for applicability checks."""


class UpgradeApi90(UpgradeApi):
    """SDDC Manager 9.0.

    The 9.0 NSX options have no isMpUpgrade and isDatapathApplianceUpgrade
    flags. isEdgeOnlyUpgrade selects the Edge phase. An empty Edge selection
    includes all Edge clusters in the default 9.0 upgrade.
    """

    # SDDC Manager 9.0 rejects vCenter drafts.
    vcenter_draft_mode = False

    def host_vsan_hcl_options(self, silence):
        raise CommandExecutionError(
            "esx_silence_vsan_hcl_during_upgrade is unsupported by SDDC Manager 9.0"
        )

    @staticmethod
    def _validate_phase(edge, mp, edge_only):
        if not edge and (not mp or edge_only):
            raise CommandExecutionError(
                "SDDC Manager 9.0 upgrades NSX Edges without the management plane "
                "only through the NSX_EDGE component"
            )

    def nsx_upgrade_spec(
        self, fqdn, *, edge, mp, datapath, edge_only, host_parallel, edge_parallel
    ):
        self._validate_phase(edge, mp, edge_only)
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
        if not _edge_scope_matches(nsx, options):
            return False
        if (
            phase.get("isHostClustersUpgradeParallel")
            is boolean(options.get("nsx_host_clusters_upgrade_parallel", False))
            and phase.get("isEdgeClustersUpgradeParallel")
            is boolean(options.get("nsx_edge_clusters_upgrade_parallel", False))
            and not nsx.get("nsxtHostClusterUpgradeSpecs")
        ):
            return True
        raise CommandExecutionError(f"Cannot confirm NSX phase for upgrade {upgrade_id}")

    def nsx_resources(self, component, options):
        self._validate_phase(
            component == "NSX_EDGE",
            boolean(options.get("nsx_mp_upgrade", True)),
            boolean(options.get("nsx_edge_only_upgrade", False)),
        )
        if component == "NSX_EDGE":
            return ("nsxtEdgeClusters",)
        return ("nsxtManagerCluster", "nsxtHostClusters", "nsxtEdgeClusters")


class UpgradeApi91(UpgradeApi):
    """SDDC Manager 9.1."""

    vcenter_draft_mode = None

    def host_vsan_hcl_options(self, silence):
        return {"silenceVsanHclDuringUpgrade": boolean(silence)}

    @staticmethod
    def _validate_phase(mp, datapath):
        if mp and datapath:
            raise CommandExecutionError(
                "NSX management plane and datapath phases cannot both be enabled"
            )
        if not mp and not datapath:
            raise CommandExecutionError("An NSX upgrade phase is required")

    def nsx_upgrade_spec(
        self, fqdn, *, edge, mp, datapath, edge_only, host_parallel, edge_parallel
    ):
        self._validate_phase(mp, datapath)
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
            or not _edge_scope_matches(nsx, options)
            or nsx.get("nsxtHostClusterUpgradeSpecs")
        )

    def nsx_resources(self, component, options):
        if component == "NSX_EDGE":
            return ("nsxtEdgeClusters", "nsxtFinalize")
        datapath = boolean(options.get("nsx_datapath_appliance_upgrade", False))
        self._validate_phase(boolean(options.get("nsx_mp_upgrade", True)), datapath)
        if boolean(options.get("nsx_edge_only_upgrade", False)):
            return ("nsxtEdgeClusters",)
        if datapath:
            return ("nsxtEdgeClusters", "nsxtFinalize")
        return ("nsxtManagerCluster",)


VERSIONS = {(9, 0): UpgradeApi90, (9, 1): UpgradeApi91}


def for_version(version):
    """Return the API for a (major, minor) version; other versions use the newest one."""
    return (VERSIONS.get(tuple(version[:2])) or VERSIONS[max(VERSIONS)])()
