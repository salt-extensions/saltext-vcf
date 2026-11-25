# VCF upgrade state

Expose `vcf-infra/` as a Salt file root, as for the existing `vc-patch` formula.
Configure connections under `saltext.vcf:sddc_manager` and upgrade inputs under
`saltext.vcf:vcf_upgrade`. An absent target fails before any submission.

```bash
salt-call state.apply vcf-upgrade.vcf-upgrade test=true
salt-call state.apply vcf-upgrade.vcf-upgrade
```

## Per-component SLS

`vcf-upgrade.vcf-upgrade` includes one SLS per component and chains them in the fixed order:

| Order | SLS | Component |
|---|---|---|
| 1 | `vcf-upgrade.sddc-manager` | `SDDC_MANAGER` |
| 2 | `vcf-upgrade.hcx` | `HCX` |
| 3 | `vcf-upgrade.nsx-manager` | `NSX_T_MANAGER` |
| 4 | `vcf-upgrade.vcenter` | `VCENTER` |
| 5 | `vcf-upgrade.host` | `HOST`, one state per configured cluster |
| 6 | `vcf-upgrade.nsx-edge` | `NSX_EDGE` (after the hosts) |

A component starts only when the previous component's SLS fully succeeded; the first failure
stops the run. Run one component alone with `salt-call state.apply vcf-upgrade.vcenter`.

Each component reads its entries from `saltext.vcf:vcf_upgrade:sequence` (the same entries as
before: `type`, `target_build`, `options`, `clusters` for `HOST`). Without a `sequence`, the
single `component_type` request is used.

## Rerun and skipping

Rerun the same state to resume. Every component (and every `HOST` cluster) has its own
checkpoint, `<cachedir>/<host>-<type>[-<cluster>]-<target>.json`, or `<checkpoint_file>.<slug>`
when `checkpoint_file` is set. Per component, the run:

- skips a component that has no `sequence` entry ("not configured");
- skips a component that is absent from the domain: no NSX (`NSX_T_MANAGER`, `NSX_EDGE`), no
  vCenter, an unknown cluster (`HOST`), or no HCX bundle for the target (`HCX`);
- skips a component whose inventory already reports the target version (`SDDC_MANAGER`,
  `NSX_T_MANAGER`, `VCENTER`, `HOST`). This needs the target bundle to still be listed. `HCX`
  and `NSX_EDGE` have no inventory version, so a rerun relies on the checkpoint;
- resumes an interrupted component from its checkpoint, and only verifies a finished one.

A skipped component never blocks the next one: the run moves on in the fixed order.

## Target build

`target_build` (or `target_version`) is optional per entry. Without one, the newest bundle of
that component in the depot is used (after the online depot sync). A component with no bundle
in the depot (for example HCX) is skipped. Once a component has started, its recorded target is
kept on reruns, so a newer build published mid-upgrade does not change it; remove that
component's checkpoint to pick up a newer build. Without a target the checkpoint is named
`<host>-<type>-latest.json`.

Prechecks still run for each component and a failed precheck stops the run.
See [configuration and recovery](../../docs/topics/vcf-upgrade.md) before deployment.
