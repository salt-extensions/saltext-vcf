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
| 7 | `vcf-upgrade.configuration` | All applicable SDDC Manager configuration upgrades for the domain |

When HOST is configured, the full workflow reconciles configuration after the
component states succeed. It applies both fixes and features through SDDC Manager
and waits for the reconciliation task. Pipelines that run the per-cluster HOST
SLS separately run `vcf-upgrade.configuration` once after their HOST jobs succeed,
using the domain's Salt target.

A component starts only when its prerequisites have succeeded;
the first failure stops dependent work. Run one component alone with
`salt-call state.apply vcf-upgrade.vcenter`.

The formula lists the full sequence in the table and syncs the online depot.
Every enabled component requires its own explicit `target_version` (an exact build
or `latest`); there is no shared build default. Override
`saltext.vcf:vcf_upgrade:sequence` with the components approved for your environment.
With `depot.type: online` and sync enabled, validation refreshes the catalog
before looking up the selected build.
The workflow fails if an applicable component still has no matching PATCH bundle.

## Upgrade targets

Set `target_release` to the domain's VCF release and `target_version` on each
component to its exact build or explicit `latest`. Neither has a default.

For a single component, `sequence` is optional. Use a one-entry sequence or set
the component fields directly under `vcf_upgrade`, as shown below. Either form
works with the full formula or the matching component SLS.

```yaml
saltext.vcf:
  vcf_upgrade:
    domain_name: example-management-domain
    target_release: "9.0.2.0"
    component_type: SDDC_MANAGER
    target_version: "9.0.2.0.25151285"
    schedule_for_later: false
```

Add `options` for component-specific settings. When scheduling for later, also
set `scheduled_timestamp`. For HOST, `clusters` and `esx_version` can also be
set directly under `vcf_upgrade`.

Use a `sequence` with one or more entries to configure each component's target
and timing:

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

## Component options

Set these values under `options` alongside the component's `target_version`.
For example, in a sequence:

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
| NSX_EDGE | `cluster_id` or `cluster_name` | unset | Select one Edge cluster by its SDDC Manager LCM resource ID or exact name in the selected domain. The ID takes precedence when both are supplied. |
| HOST | `cluster_id` or `cluster_name`, `personality_id` or `personality_name` | unset | Select a cluster and an existing personality. IDs take precedence over names supplied at the same level. A selector in a `clusters` item replaces both forms from the entry `options`, and entry options replace both forms from shared options. Without a personality selector the formula prepares and imports an image. |
| HOST | `parallel_upgrade` | `true` | Request parallel upgrade. |
| HOST | `esx_enable_quickboot`, `esx_enable_quick_patch`, `esx_evacuate_offline_vms` | `true` | Control the corresponding ESXi upgrade options. |
| HOST | `esx_enforce_hcl_validation` | `false` | Request HCL validation enforcement during ESXi remediation. |
| HOST | `esx_silence_vsan_hcl_during_upgrade` | unset | Control temporary silencing of vSAN HCL alarms on SDDC Manager 9.1. The server defaults to `true` when omitted. |
| HOST | `esx_pre_remediation_power_action` | `DO_NOT_CHANGE_VMS_POWER_STATE` | VM power action before remediation. |
| HOST | `esx_upgrade_failure_action` | `RETRY` | Action on upgrade failure. |
| HOST | `esx_upgrade_failure_retry_count`, `esx_upgrade_failure_retry_delay` | `3`, `300` | Retry count and delay passed to SDDC Manager. |
| HOST | `esx_quick_patch_mode` | unset | Quick patch mode; when omitted, SDDC Manager selects its behavior. |

Set these under `saltext.vcf:vcf_upgrade:options` or an individual HOST
sequence entry's `options`; entry options override shared options. For example:

```yaml
saltext.vcf:
  vcf_upgrade:
    options:
      esx_enforce_hcl_validation: false
```

SDDC Manager 9.0 accepts `esx_enforce_hcl_validation` and rejects explicit
`esx_silence_vsan_hcl_during_upgrade` values.
Explicit quick-patch modes must be returned by SDDC Manager to resume a draft.

For `NSX_EDGE`, the workflow selects the datapath phase and overrides the
management-plane, datapath and Edge-only flags. Pass `options.cluster_name`
on a Salt target representing one Edge cluster. The workflow resolves the name
to the LCM resource ID and uses that ID for applicability, draft recovery and
post-upgrade verification.
Omit both selectors to upgrade all eligible Edge clusters in the domain.

## ESXi image configuration

Omit `clusters` or leave it empty to upgrade all clusters in the selected SDDC
Manager domain. The HOST state discovers the clusters when it runs and upgrades
them one at a time. Set `domain_name` to the exact SDDC Manager domain name or
set `domain_id` to its UUID. When both are set, `domain_id` takes precedence.
To upgrade only specific clusters, list their SDDC Manager cluster IDs or exact
cluster names under `clusters`, or supply a selector in `options`. Names are
resolved within the selected domain; `cluster_id` takes precedence when both
selectors are supplied.
The image state reads the ESXi target from the selected HOST bundle and matches its
build to a base image in the vCenter vLCM depot. To specify the exact depot image
version explicitly, set the optional `esx_version` on the HOST entry or a cluster.
Configure `saltext.vcf:vcenter` with the registered vCenter host and credentials.
When using a profile, its vCenter connection can be configured alongside its SDDC
Manager connection.

Set `options.personality_name` to the exact name of an existing SDDC Manager
personality, or set `options.personality_id` to its ID. When both are present,
the ID takes precedence. The HOST state uses the selected personality without
creating or importing an image. A missing or ambiguous name fails the state.
SDDC Manager supports only one personality for each version. All clusters and
hosts managed by the same SDDC Manager must share that version's personality.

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
| `validate` | `vcf_upgrade.component_validated` | Resolves the target and checks applicability. Refreshes the online catalog before bundle lookup when sync is enabled. |
| `precheck` | `vcf_upgrade.component_prechecked` | Downloads the bundle, creates the draft and runs the prechecks. Never starts the upgrade. |
| `upgrade` | `vcf_upgrade.component_upgraded` | Executes the upgrade and waits for it to finish. Prechecks that have not passed are run first. |
| `report` | `vcf_upgrade.component_reported` | Verifies the target version in the inventory. Fails if the component was not upgraded. |

For `SDDC_MANAGER`, creating the upgrade starts it, so `precheck` stops after its check set and
`upgrade` creates it. With several `HOST` clusters, a cluster starts after the previous
cluster's inventory verification. The HOST state runs the same steps internally for
each cluster discovered at runtime.

## Rerun and skipping

Rerun the same state to resume. SDDC Manager supplies the current progress for each component and HOST cluster. The run

- skips a component that is not configured through `sequence` or `component_type`;
- skips HCX, NSX or vCenter when SDDC Manager confirms the component is absent
- checks current applicability for the selected bundle, NSX phase or ESXi cluster
- resumes matching active upgrades and verifies completion against current server responses

An invalid cluster selector fails validation. Equal inventory versions and historical
success alone cannot confirm completion. A deferred validation needs a downloaded
preview or server-side draft validation. A direct upgrade requires explicit server
eligibility. Pending prerequisites and unresolved completion are reported to the caller.

For hosts, reruns look up the imported personality by its name derived from the domain,
cluster and target. Resolve ambiguous upgrade or personality records in SDDC Manager.

## Target version

Set an exact version and build or explicit `latest` on each component's
`target_version`. Component entries do not inherit a target from the enclosing
configuration or from `target_release`. With `latest`, the workflow resumes a
matching unfinished upgrade or selects the newest matching PATCH bundle.
Set `domain_name` or `domain_id` only in `vcf_upgrade` configuration.
All sequence components use that domain. If both are set, `domain_id` takes precedence.
Set `schedule_for_later: false` to approve immediate execution, or
set it to `true` and supply a future, timezone-qualified `scheduled_timestamp`.
Set `draft_mode: false` on a vCenter entry to submit it directly after prechecks.
This is the default with SDDC Manager 9.0, which does not support vCenter drafts.

Prechecks still run for each component and a failed precheck stops the run.
See [configuration and recovery](../../docs/topics/vcf-upgrade.md) before deployment.
