{#- Full VCF upgrade: one entry point that runs each upgrade workflow in order.

    1. fleet-lcm-upgrade.fleet-lcm-upgrade                 Fleet Lifecycle service
    2. mgmt-components-upgrade.mgmt-components-upgrade     management components
    3. vcf-upgrade.vcf-upgrade                             SDDC Manager, HCX, NSX, vCenter, hosts, NSX Edge

    A workflow starts only after the previous workflow's whole SLS succeeded; the first failure
    stops the run. Every workflow is resumable, so rerun this same state to continue where the
    last run stopped (finished components are skipped).

    To add a workflow, include its SLS and make the first state of that SLS require the SLS
    before it, as the mgmt-components-upgrade entry below does.

    Run:  salt-call --local state.apply vcf-full-upgrade.vcf-full-upgrade [test=True]
-#}
include:
  - fleet-lcm-upgrade.fleet-lcm-upgrade
  - mgmt-components-upgrade.mgmt-components-upgrade
  - vcf-upgrade.vcf-upgrade

extend:
  mgmt-components-upgrade-ready:
    vcf_mgmt_components_upgrade.ready_validated:
      - require:
        - sls: fleet-lcm-upgrade.fleet-lcm-upgrade
  vcf-upgrade-sddc-manager-gate:
    test.succeed_without_changes:
      - require:
        - sls: mgmt-components-upgrade.mgmt-components-upgrade
