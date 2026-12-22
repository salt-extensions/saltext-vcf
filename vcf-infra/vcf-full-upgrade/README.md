# vcf-full-upgrade

Single entry point for the whole VCF upgrade. Runs, in order:

1. `fleet-lcm-upgrade` (Fleet Lifecycle)
2. `mgmt-components-upgrade` (management components)
3. `vcf-upgrade` (SDDC Manager, HCX, NSX Manager, vCenter, hosts, NSX Edge)

```bash
salt-call --local state.apply vcf-full-upgrade.vcf-full-upgrade test=True
salt-call --local state.apply vcf-full-upgrade.vcf-full-upgrade
```

Each workflow keeps its own pillar (`fleet-lcm-upgrade`, `mgmt-components-upgrade`,
`saltext.vcf:vcf_upgrade`). A workflow starts after the previous one fully succeeds and the first
failure stops the run. Rerun the same command to resume.
