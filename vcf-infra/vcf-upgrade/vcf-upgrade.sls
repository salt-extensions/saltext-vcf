{#- Full ordered VCF upgrade.

    Each component has its own SLS under vcf-upgrade/. They are included here and chained in
    the fixed order domain release preparation, SDDC Manager, HCX, NSX Manager,
    vCenter, ESX hosts, NSX Edge, and domain configuration reconciliation. A component
    starts only after the previous component's SLS fully succeeded, and the first failure stops
    the run. The workflow skips unconfigured components, components absent from the
    domain and components already at the target.
    Rerun to resume: finished components are skipped and an interrupted one
    discovers progress in SDDC Manager.

    Run a single component:  state.apply vcf-upgrade.<slug>   (e.g. vcenter)
-#}
{% from "vcf-upgrade/map.jinja" import by_type with context %}
include:
  - vcf-upgrade.sddc-manager
  - vcf-upgrade.hcx
  - vcf-upgrade.nsx-manager
  - vcf-upgrade.vcenter
  - vcf-upgrade.host
  - vcf-upgrade.nsx-edge
{% if by_type.get('HOST') %}
  - vcf-upgrade.configuration
{% endif %}

extend:
  vcf-upgrade-hcx-gate:
    test.succeed_without_changes:
      - require:
        - sls: vcf-upgrade.sddc-manager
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
{% if by_type.get('HOST') %}
  vcf-upgrade-configuration:
    vcf_upgrade.configuration_reconciled:
      - require:
        - sls: vcf-upgrade.nsx-edge
{% endif %}
