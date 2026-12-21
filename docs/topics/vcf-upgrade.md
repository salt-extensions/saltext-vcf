# VCF upgrades through SDDC Manager

`vcf_upgrade` ports the standalone `saltext_vcf_automation` lifecycle workflow
into `saltext.vcf`. Like `vcf_vc_patch`, it separates API clients, execution
functions, and declarative states. It manages SDDC Manager upgrades and the
NSX/vCenter/HOST draft workflow through SDDC Manager; `vcf_vc_patch` continues
to manage vCenter appliance updates through VAMI.

The implementation has local API simulation and regression coverage. Target
VCF builds and a live upgrade have **not** been validated. Verify captured
request fields against the API schema of your exact source and target builds.

## Configuration

Use the existing SDDC Manager connection pillar. Load credentials from your
secret backend. HTTPS certificate verification defaults to true; install the
appropriate CA trust on the minion.

### Single component without a sequence

For a single component, `sequence` is optional. Set `component_type`,
`target_version`, and `schedule_for_later` directly under `vcf_upgrade`:

```yaml
saltext.vcf:
  sddc_manager:
    host: sddc-manager.example.test
    username: administrator@vsphere.local
    # password: supply through an encrypted pillar/secret backend
    verify_ssl: true
  vcf_upgrade:
    # Illustrative release and component build; replace with supported values.
    target_release: "9.0.0.0"
    component_type: SDDC_MANAGER
    target_version: "9.0.0-24703748"
    domain_name: example-management-domain
    schedule_for_later: false # Immediate execution
    lifecycle:
      bundle_timeout_seconds: 14400
      precheck_timeout_seconds: 7200
      upgrade_timeout_seconds: 43200
      poll_interval_seconds: 60
```

### Components in a sequence

Use `sequence` for one or more components. The following `vcf_upgrade` block
selects the same single component as the example above. Keep the same
connection and any shared lifecycle settings.

```yaml
saltext.vcf:
  vcf_upgrade:
    target_release: "9.0.0.0"
    domain_name: example-management-domain
    sequence:
      - type: SDDC_MANAGER
        target_version: "9.0.0-24703748"
        schedule_for_later: false
```

### Shared settings

All execution functions accept `profile=<name>` to select the existing
`saltext.vcf:profiles:<name>:sddc_manager` connection. Upgrade settings remain
under the common `saltext.vcf:vcf_upgrade` key. Set `domain_id` or `domain_name`
on `vcf_upgrade` to select the domain for either form. Use the exact name
shown in SDDC Manager. `domain_id` wins when both keys are set.
Each enabled component requires an exact build or explicit `latest` in
`target_version`. With `latest`, a workflow resumes a matching unfinished
upgrade before selecting the newest matching depot bundle.
Put component-specific settings under `options` alongside `target_version`.

Set `target_release` to the domain's VCF release, such as `9.0.0.0`, without a
component build. There is no default release or component target.
The upgrade SLS files use `target_release` as the desired saved release for the
selected domain, including the standalone SDDC Manager upgrade. If the saved
target differs, SDDC Manager must validate the new target before Salt saves it.

To read the domain release target currently saved in SDDC Manager:

```bash
salt-call vcf_upgrade.get_domain_release domain_name=example-workload-domain
```

The response's `targetVersion` is empty when no target release is selected.

## Discover available versions

With the SDDC Manager connection configured, list newer compatible release
candidates for the selected component and domain:

```bash
salt-call vcf_upgrade.list_target_versions SDDC_MANAGER \
  domain_name=example-management-domain min_bump=ANY
```

Choose a returned release and list its exact PATCH bundle versions. The release
below is illustrative; replace it with the release you want to inspect:

```bash
salt-call vcf_upgrade.list_bundle_builds 9.1.0.0 SDDC_MANAGER PATCH
```

Copy the returned version/build string into `target_version` directly under
`vcf_upgrade` for the single-component form, or into the matching sequence
entry. If the output includes `(released YYYY-MM-DD)`, omit that annotation:

```yaml
target_version: "<version-build returned by list_bundle_builds>"
```

Replace `SDDC_MANAGER` in both commands with `VCENTER`, `NSX_T_MANAGER`, or `HOST`
to inspect another component. Both commands are read-only and use the existing
SDDC Manager catalog; they do not sync the depot or download bundles.

Release discovery lists compatible VCF release records that are newer than the
current domain release, comparing the first four version components. The default
`min_bump=ANY` includes newer releases within the same major and minor version;
`MAJOR_OR_MINOR` filters those out. Build-only differences are not compared.
This is not an inventory of component patches and does not establish a supported
upgrade path; confirm that against the source and target release documentation.
Pass both the component and image type to `list_bundle_builds`, `download_bundle`,
and `plan`. Use the exact image type advertised by the depot. Upgrade workflows
request `PATCH` for the component being upgraded. For an SDDC Manager bundle
whose component reports `UNKNOWN`, Salt verifies the bundle ID and exact
component version against the release catalog's PATCH entries.

## Preview and execute

With `vcf-infra/` in the Salt file roots, use the formula to preview and apply
either pillar form:

```bash
salt-call state.apply vcf-upgrade.vcf-upgrade test=true
salt-call state.apply vcf-upgrade.vcf-upgrade
```

To call the single-component function or state directly, use a domain with its
target release already selected. Pass the component and target build to each
call. Replace `<version-build>` with the version returned by
`list_bundle_builds`.

```bash
salt-call vcf_upgrade.run component_type=SDDC_MANAGER \
  domain_name=example-management-domain target_version='<version-build>' dry_run=true

salt-call state.single vcf_upgrade.upgraded name=management-upgrade \
  component_type=SDDC_MANAGER domain_name=example-management-domain \
  target_version='<version-build>' schedule_for_later=false test=true

salt-call state.single vcf_upgrade.upgraded name=management-upgrade \
  component_type=SDDC_MANAGER domain_name=example-management-domain \
  target_version='<version-build>' schedule_for_later=false
```

The state downloads the selected bundle, creates the upgrade, polls completion,
and verifies inventory against the bundle's **per-component** target version.
It rejects ambiguous builds, unrelated HOST clusters, and failed prechecks.
Read-only states and dry runs submit no upgrades. A dry run
still needs API access and valid configuration; it does not run actual prechecks.

SDDC Manager upgrades use direct submission. The workflow runs prechecks before
submitting them. NSX and HOST use drafts and prechecks before execution. vCenter
uses direct submission after prechecks by default with SDDC Manager 9.0 and uses a
draft by default with later SDDC Manager versions. Set `draft_mode` explicitly to
override the default when required by the server.

`execute_upgrade` verifies that the upgrade ID matches the requested component,
domain and resolved build, then runs or verifies its prechecks before committing the
draft. Provide those values through the call or the existing upgrade pillar. A
precheck-only operation and draft creation can omit execution timing.

## Explicit component sequencing

List the components approved for your release and environment in
`saltext.vcf:vcf_upgrade:sequence`. The formula lists the full component order by default, but every enabled entry
requires its own explicit exact build or `latest` before it can run. Override
`sequence` with the approved components and their individual targets. There is no
enclosing `target_version` fallback. Direct component calls require an explicit
`target_version` argument. Set `domain_id` or `domain_name` only on the enclosing
`vcf_upgrade` configuration; all sequence components use that domain.

On SDDC Manager 9.0, Salt sends an empty Edge cluster selection for the NSX
Manager phase and uses the Edge-only option for the later NSX Edge phase. This
separation relies on SDDC Manager's data-plane optimization workflow. The 9.0
upgrade detail API does not distinguish an omitted Edge selection from an
explicitly empty selection, so do not reuse drafts created with a different
selection for the Manager phase. On 9.0, `NSX_T_MANAGER` must include the
management plane and rejects `nsx_edge_only_upgrade`; use `NSX_EDGE` for the
Edge phase.

```yaml
saltext.vcf:
  vcf_upgrade:
    domain_id: REPLACE_SDDC_MANAGER_DOMAIN_UUID
    target_release: "9.1.0.0"
    sequence:
      - type: NSX_T_MANAGER
        target_version: "9.1.0-12345678"
        schedule_for_later: false
        options:
          nsx_mp_upgrade: true
          nsx_datapath_appliance_upgrade: false
      - type: VCENTER
        target_version: "9.1.0-23456789"
        schedule_for_later: false
      - type: HOST
        target_version: "9.1.0-34567890"
        schedule_for_later: false
        clusters:
          - name: management
            cluster_id: REPLACE_CLUSTER_UUID
            personality_id: REPLACE_IMPORTED_PERSONALITY_UUID
```

The NSX defaults perform an MP-only upgrade, following the supplied capture.
When invoking `sequence_completed` directly, HOST requires an already imported,
compatible personality. For `ReducedDowntimeMigration`, vCenter temporary networking is `AUTOMATIC` (DHCP, the default) or `STATIC`; `STATIC` requires `vcenter_temporary_ip`, `vcenter_temporary_subnet_mask` and `vcenter_temporary_gateway` in `options`.
Component options are passed in the `options` dictionary, not as connection
keywords.

```bash
salt-call state.single vcf_upgrade.sequence_completed name=vcf-lifecycle test=true
salt-call state.single vcf_upgrade.sequence_completed name=vcf-lifecycle
```

With `vcf-infra/` in file roots, `state.apply vcf-upgrade.vcf-upgrade` runs one SLS per
component (`sddc-manager`, `hcx`, `nsx-manager`, `vcenter`, `host`, `nsx-edge`) in that order,
using SDDC Manager applicability and resource status. The SLS can skip unconfigured
or absent components and work SDDC Manager confirms is complete for the requested scope. Validation fails when an applicable component has no matching PATCH
bundle.
A rerun resumes where the last run stopped. The
HOST SLS resolves the ESXi image version from the selected HOST bundle unless the cluster
specifies `esx_version`. It imports the image before creating the upgrade draft. See the
[formula configuration](../../vcf-infra/vcf-upgrade/README.md#esxi-image-configuration).

When HOST is selected, the full SLS runs `vcf-upgrade.configuration` after the
component upgrades. The state asks SDDC Manager to apply all applicable domain
configuration upgrades and waits for the task to succeed. It resumes a matching
active reconciliation for that domain. If a submission loses its response and
no unique new reconciliation can be found, inspect SDDC Manager tasks before
retrying.

Set `schedule_for_later: false` to approve an immediate start. For a scheduled
start, set `schedule_for_later: true` and supply a future, timezone-qualified
`scheduled_timestamp`. Monitoring remains bounded by `upgrade_timeout_seconds`,
so a distant schedule can time out locally while the remote upgrade remains scheduled.

## Resume and recovery

Rerun with the same endpoint, domain, target and options. The workflow queries upgrade
history and check sets before submitting work. It resumes a matching draft or active
upgrade and verifies completion through current applicability and inventory health.
For NSX Edge, this uses the selected bundle and Edge cluster scope, plus Edge health.
During a sequence that upgrades SDDC Manager, later components use its API after
that upgrade completes. A preview can report their applicability as deferred.
Inspect the reported remote
IDs in SDDC Manager if the resource scope, task outcome or matching operation is ambiguous.
For a terminal failed upgrade, the workflow reads its task: a non-retryable failure is
history and a new upgrade can be created; a retryable failure is prechecked and retried
through the task API. The retry starts at once, so it requires `schedule_for_later: false`.
Failure to confirm the task status or retryability stops the run.
A recovered draft must expose the requested upgrade options. For example, some
versions omit temporary network settings from the vCenter Reduced Downtime Migration
upgrade response. An operator must verify and complete that draft in SDDC Manager.

Live workflows take a nonblocking lock for the SDDC Manager hostname under the minion's
`cachedir/vcf-upgrade-locks`. The empty lock file carries no workflow progress.
The OS releases the lock when the worker exits. Read-only runs do not acquire it.
Coordinate workers on different minions because remote discovery and submission are separate API calls.

If postvalidation fails because inventory is stale or unhealthy, rerun after
checking the environment. The discovered upgrade ID is monitored again; no replacement
upgrade is created. API success verifies completion and inventory version/status,
not application availability, backups, hardware compatibility, or every NSX
transport node. Keep live acceptance checks specific to your environment.
