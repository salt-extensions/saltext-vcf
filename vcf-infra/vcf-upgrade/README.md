# VCF upgrade state

Expose `vcf-infra/` as a Salt file root, as for the existing
`vc-patch` formula. Configure connections under
`saltext.vcf:sddc_manager` and upgrade inputs under
`saltext.vcf:vcf_upgrade`.

```bash
salt-call state.apply vcf-upgrade.vcf-upgrade test=true
salt-call state.apply vcf-upgrade.vcf-upgrade
```

## Per-component SLS

`vcf-upgrade.vcf-upgrade` includes one SLS per component and chains
them in the fixed order:

| Order | SLS                        | Component                        |
| ----- | -------------------------- | -------------------------------- |
| 1     | `vcf-upgrade.sddc-manager` | `SDDC_MANAGER`                   |
| 2     | `vcf-upgrade.hcx`          | `HCX`                            |
| 3     | `vcf-upgrade.nsx-manager`  | `NSX_T_MANAGER`                  |
| 4     | `vcf-upgrade.vcenter`      | `VCENTER`                        |
| 5     | `vcf-upgrade.host`         | `HOST`, one workflow per cluster |
| 6     | `vcf-upgrade.nsx-edge`     | `NSX_EDGE` (after the hosts)     |

A component starts only when the previous component's SLS fully
succeeded; the first failure stops the run. Run one component alone
with `salt-call state.apply vcf-upgrade.vcenter`.

The formula defaults to the full sequence in the table and syncs the
online depot. Use `saltext.vcf:vcf_upgrade:sequence` to override the
list with entries containing `type`, `target_build`, `options`, or
`clusters` for `HOST`. An explicit `component_type` without a
`sequence` selects just that component.

## ESXi image configuration

Omit `clusters` or leave it empty to upgrade all clusters in the
selected SDDC Manager domain. The HOST state discovers the clusters
when it runs and upgrades them one at a time. Set `domain_id` to
select a workload domain. The default is the management domain. To
upgrade only specific clusters, list their SDDC Manager cluster IDs
under `clusters`. The image state reads the ESXi target from the
selected HOST bundle and matches its build to a base image in the
vCenter vLCM depot. To specify the exact depot image version
explicitly, set the optional `esx_version` on the HOST entry or a
cluster. Configure `saltext.vcf:vcenter` with the registered vCenter
host and credentials. When using a profile, its vCenter connection can
be configured alongside its SDDC Manager connection.

```yaml
saltext.vcf:
  vcenter:
    host: vcenter.example.test
    username: administrator@vsphere.local
    # Supply password through your Salt secret backend.
  vcf_upgrade:
    sequence:
      - type: HOST
```

The installed `saltext-vcf` wheel contains the image workflow.

## Steps

Each component and explicitly listed HOST cluster runs as separate
states, `vcf-upgrade-<slug>[-<cluster>]-<step>`. Each state requires
the preceding step.

| Step                | State function                     | What it does                                                                                                         |
| ------------------- | ---------------------------------- | -------------------------------------------------------------------------------------------------------------------- |
| `image` (HOST only) | `vcf_upgrade.host_image_imported`  | Commits the vCenter image and imports it into SDDC Manager. Saves the returned personality ID for the upgrade draft. |
| `validate`          | `vcf_upgrade.component_validated`  | Changes nothing: resolves the target, checks the bundle and whether the component applies.                           |
| `precheck`          | `vcf_upgrade.component_prechecked` | Downloads the bundle, creates the draft and runs the prechecks. Never starts the upgrade.                            |
| `upgrade`           | `vcf_upgrade.component_upgraded`   | Executes the upgrade and waits for it to finish. Prechecks that have not passed are run first.                       |
| `report`            | `vcf_upgrade.component_reported`   | Verifies the target version in the inventory. Fails if the component was not upgraded.                               |

For `SDDC_MANAGER`, creating the upgrade starts it, so `precheck`
stops after its check set and `upgrade` creates it. With several
`HOST` clusters, a cluster starts after the previous cluster's
inventory verification. The HOST state runs the same steps internally
for each cluster discovered at runtime.

## Rerun and skipping

Rerun the same state to resume. Every component (and every `HOST`
cluster) has its own checkpoint,
`<cachedir>/<host>-<type>[-<cluster>]-<target>.json`, or
`<checkpoint_file>.<slug>` when `checkpoint_file` is set. Per
component, the run:

- skips a component that has no `sequence` entry ("not configured");
- skips a component with no matching upgrade bundle in the depot
- skips a component that is absent from the domain, including HCX, NSX
  (`NSX_T_MANAGER`, `NSX_EDGE`), vCenter, or an unknown cluster
  (`HOST`);
- skips a component whose inventory already reports the target version
  (`SDDC_MANAGER`, `NSX_T_MANAGER`, `VCENTER`, `HOST`). This needs the
  target bundle to still be listed;
- skips `NSX_EDGE` when SDDC Manager upgrade history confirms a
  completed domain-wide NSX datapath upgrade for the selected bundle,
  even from another minion. HCX reruns rely on their checkpoint;
- resumes an interrupted component from its checkpoint, and only
  verifies a finished one.

A skipped component never blocks the next one: the run moves on in the
fixed order.

For hosts, reruns reuse the imported personality ID from the cluster
checkpoint. If an image submission was interrupted, check the named
image in vCenter and SDDC Manager before reconciling the checkpoint. A
checkpoint for a host draft created with a pillar personality belongs
to the earlier workflow. Resolve that draft in SDDC Manager before
starting a new image-based upgrade for the same cluster.

## Target build

`target_build` (or `target_version`) is optional per entry. When
omitted, the newest upgrade bundle for that component in the depot is
used after the online depot sync. The default checkpoint is named
`<host>-<type>-<target-build>.json` using the resolved bundle version.
Host upgrades include the cluster ID before the target build. A rerun
reuses the recorded target. Archive the checkpoint after confirming
the upgrade has finished to pick up a newer build.

Prechecks still run for each component and a failed precheck stops the
run. See
[configuration and recovery](../../docs/topics/vcf-upgrade.md) before
deployment.
