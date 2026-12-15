# VCF upgrade state

Expose `vcf-infra/` as a Salt file root, as for the existing `vc-patch` formula.
Configure connections under `saltext.vcf:sddc_manager` and upgrade inputs under
`saltext.vcf:vcf_upgrade`.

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
| 5 | `vcf-upgrade.host` | `HOST`, one workflow per cluster |
| 6 | `vcf-upgrade.nsx-edge` | `NSX_EDGE` (after the hosts) |

A component starts only when the previous component's SLS fully succeeded; the first failure
stops the run. Run one component alone with `salt-call state.apply vcf-upgrade.vcenter`.

The formula lists the full sequence in the table and syncs the online depot.
Every enabled component requires its own explicit `target_version` (an exact build
or `latest`); there is no shared build default. Override
`saltext.vcf:vcf_upgrade:sequence` with the components approved for your environment.
For a single component, use a one-entry sequence. The selected build must already
be visible in the depot during validation.

## Domain release

Set the VCF release separately from component builds:

```yaml
saltext.vcf:
  vcf_upgrade:
    domain_name: example-workload-domain
    target_release: "9.0.0.0"
    sequence:
      - type: NSX_T_MANAGER
        target_version: "9.0.0-24733063"
        schedule_for_later: false
      - type: HOST
        target_version: "9.0.0-24755229"
        schedule_for_later: false
```

With this pillar assigned, run `state.apply vcf-upgrade.domain-release test=true`,
then `state.apply vcf-upgrade.domain-release`. This standalone state validates and
saves the domain release without starting an upgrade. Component and full-upgrade
SLS files do not include it automatically. There is no default `target_release`.

A matching saved release is unchanged. Conflicting or partially configured plans,
failed or warning validations, and additional/ambiguous NSX domain associations
stop preparation for review. The `isShared` flag alone does not imply multiple
domains. Component submissions require their exact bundle to be `AVAILABLE` for
the domain after downloading; saving the release may reveal earlier prerequisites.

## Component options

Set these values under `options` in a component's `sequence` entry. For example:

```yaml
sequence:
  - type: VCENTER
    target_version: "9.0.0-<vcenter-build>"
    options:
      vcenter_upgrade_mechanism: InPlace
```

The mechanism is optional. When omitted, the request leaves it to SDDC Manager
to select the upgrade path. Known values include `InPlace`, `Migration`, and
`ReducedDowntimeMigration`; availability depends on the installed and target
versions and the SDDC Manager configuration. An explicitly selected unsupported
mechanism is rejected by SDDC Manager.

The following options are passed to SDDC Manager for the corresponding component.
An unset value means the field is omitted; the server determines its behavior.

| Component | Option | Default | Purpose |
|---|---|---|---|
| VCENTER | `vcenter_upgrade_mechanism` | unset | Optional upgrade mechanism override. |
| VCENTER | `vcenter_appliance_size`, `vcenter_appliance_storage_size` | unset | Target appliance and storage sizes. |
| VCENTER | `vcenter_network_mode` | unset | Temporary network: `AUTOMATIC` or `STATIC`. |
| VCENTER | `vcenter_temporary_ip`, `vcenter_temporary_subnet_mask`, `vcenter_temporary_gateway` | unset | IPv4 settings; all three are required for `STATIC`. |
| NSX_T_MANAGER | `nsx_mp_upgrade` | `true` | Upgrade the management plane. |
| NSX_T_MANAGER | `nsx_datapath_appliance_upgrade` | `false` | Upgrade datapath appliances. At least one of management plane and datapath must be enabled. |
| NSX_T_MANAGER | `nsx_edge_only_upgrade` | `false` | Request Edge-only upgrade where the API supports it. |
| NSX_T_MANAGER | `nsx_host_clusters_upgrade_parallel`, `nsx_edge_clusters_upgrade_parallel` | `false` | Upgrade the respective clusters in parallel. |
| HOST | `cluster_id`, `personality_id` | unset | Select a cluster and imported image personality. The formula normally discovers or prepares these. |
| HOST | `parallel_upgrade` | `true` | Request parallel upgrade. |
| HOST | `esx_enable_quickboot`, `esx_enable_quick_patch`, `esx_evacuate_offline_vms`, `esx_silence_vsan_hcl_during_upgrade` | `true` | Control the corresponding ESXi upgrade options. |
| HOST | `esx_pre_remediation_power_action` | `DO_NOT_CHANGE_VMS_POWER_STATE` | VM power action before remediation. |
| HOST | `esx_upgrade_failure_action` | `RETRY` | Action on upgrade failure. |
| HOST | `esx_upgrade_failure_retry_count`, `esx_upgrade_failure_retry_delay` | `3`, `300` | Retry count and delay passed to SDDC Manager. |
| HOST | `esx_quick_patch_mode` | `AUTO` | Quick patch mode. |

For `NSX_EDGE`, the workflow selects the datapath phase and overrides the
management-plane, datapath and Edge-only flags.

## ESXi image configuration

Omit `clusters` or leave it empty to upgrade all clusters in the selected SDDC
Manager domain. The HOST state discovers the clusters when it runs and upgrades
them one at a time. Set `domain_name` to the exact SDDC Manager domain name or
set `domain_id` to its UUID. When both are set, `domain_id` takes precedence.
To upgrade only specific clusters, list their SDDC Manager
cluster IDs under `clusters`.
The image state reads the ESXi target from the selected HOST bundle and matches its
build to a base image in the vCenter vLCM depot. To specify the exact depot image
version explicitly, set the optional `esx_version` on the HOST entry or a cluster.
Configure `saltext.vcf:vcenter` with the registered vCenter host and credentials.
When using a profile, its vCenter connection can be configured alongside its SDDC
Manager connection.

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

Each component and explicitly listed HOST cluster runs as separate states,
`vcf-upgrade-<slug>[-<cluster>]-<step>`. Each state requires the preceding step.

| Step | State function | What it does |
|---|---|---|
| `image` (HOST only) | `vcf_upgrade.host_image_imported` | Commits the vCenter image and imports it into SDDC Manager. Saves the returned personality ID for the upgrade draft. |
| `validate` | `vcf_upgrade.component_validated` | Changes nothing: resolves the target, checks the bundle and whether the component applies. |
| `precheck` | `vcf_upgrade.component_prechecked` | Downloads the bundle, creates the draft and runs the prechecks. Never starts the upgrade. |
| `upgrade` | `vcf_upgrade.component_upgraded` | Executes the upgrade and waits for it to finish. Prechecks that have not passed are run first. |
| `report` | `vcf_upgrade.component_reported` | Verifies the target version in the inventory. Fails if the component was not upgraded. |

For `SDDC_MANAGER`, creating the upgrade starts it, so `precheck` stops after its check set and
`upgrade` creates it. With several `HOST` clusters, a cluster starts after the previous
cluster's inventory verification. The HOST state runs the same steps internally for
each cluster discovered at runtime.

## Rerun and skipping

Rerun the same state to resume. SDDC Manager supplies the current progress for each component and HOST cluster. The run

- skips a component that has no `sequence` entry ("not configured");
- skips a component with no matching upgrade bundle in the depot
- skips a component that is absent from the domain, including HCX, NSX (`NSX_T_MANAGER`,
  `NSX_EDGE`), vCenter, or an unknown cluster (`HOST`);
- skips a component whose inventory already reports the target version (`SDDC_MANAGER`,
  `NSX_T_MANAGER`, `VCENTER`, `HOST`). This needs the target bundle to still be listed;
- skips `NSX_EDGE` when SDDC Manager upgrade history confirms a completed domain-wide NSX
  datapath upgrade for the selected bundle, even from another minion;
- resumes an existing upgrade for the same resource and bundle and verifies a finished one.

For hosts, reruns look up the imported personality by its name derived from the domain,
cluster and target. Resolve ambiguous upgrade or personality records in SDDC Manager.

## Target version

Set an exact version and build or explicit `latest` on each component's
`target_version`. Component entries do not inherit a target from the enclosing
configuration or from `target_release`. With `latest`, the workflow resumes a
matching unfinished upgrade or selects the newest matching PATCH bundle.
Set `domain_name` or `domain_id`
in the existing upgrade spec or sequence entry. Entries with either key use their
own selector. Other entries inherit the selector from `vcf_upgrade`.
Set `schedule_for_later: false` to approve immediate execution, or
set it to `true` and supply a future, timezone-qualified `scheduled_timestamp`.

Prechecks still run for each component and a failed precheck stops the run.
See [configuration and recovery](../../docs/topics/vcf-upgrade.md) before deployment.
