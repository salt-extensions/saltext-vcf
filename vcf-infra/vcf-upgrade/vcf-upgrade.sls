{#- Full ordered VCF upgrade.

    Each component has its own SLS under vcf-upgrade/. They are included here and chained in
    the fixed order SDDC Manager, domain release preparation, HCX, NSX Manager,
    vCenter, ESX hosts, NSX Edge: a component
    starts only after the previous component's SLS fully succeeded, and the first failure stops
    the run. The workflow skips unconfigured components, components without a matching
    depot bundle, components absent from the domain and components already at the target.
    Rerun to resume: finished components are skipped and an interrupted one
    discovers progress in SDDC Manager.

    Run a single component:  state.apply vcf-upgrade.<slug>   (e.g. vcenter)
-#}
include:
  - vcf-upgrade.sddc-manager
  - vcf-upgrade.domain-release
  - vcf-upgrade.hcx
  - vcf-upgrade.nsx-manager
  - vcf-upgrade.vcenter
  - vcf-upgrade.host
  - vcf-upgrade.nsx-edge

extend:
  vcf-upgrade-domain-release:
    vcf_upgrade.domain_release_prepared:
      - require:
        - sls: vcf-upgrade.sddc-manager
  vcf-upgrade-hcx-gate:
    test.succeed_without_changes:
      - require:
        - vcf_upgrade: vcf-upgrade-domain-release
  vcf-upgrade-nsx-manager-gate:
    test.succeed_without_changes:
      - require:
        - sls: vcf-upgrade.hcx
  vcf-upgrade-vcenter-gate:
    test.succeed_without_changes:
      - require:
        - sls: vcf-upgrade.nsx-manager
  vcf-upgrade-host-gate:
    test.succeed_without_changes:
      - require:
        - sls: vcf-upgrade.vcenter
  vcf-upgrade-nsx-edge-gate:
    test.succeed_without_changes:
      - require:
        - sls: vcf-upgrade.host
