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

```yaml
saltext.vcf:
  sddc_manager:
    host: sddc-manager.example.test
    username: administrator@vsphere.local
    # password: supply through an encrypted pillar/secret backend
    verify_ssl: true
  vcf_upgrade:
    # Illustrative value: replace with a discovered, supported exact build.
    target_build: "9.1.0-12345678"
    component_type: SDDC_MANAGER
    # domain_id: optional; otherwise resolve the MANAGEMENT domain
    lifecycle:
      bundle_timeout_seconds: 14400
      precheck_timeout_seconds: 7200
      upgrade_timeout_seconds: 43200
      poll_interval_seconds: 60
```

All execution functions accept `profile=<name>` to select the existing
`saltext.vcf:profiles:<name>:sddc_manager` connection. Upgrade settings remain
under the common `saltext.vcf:vcf_upgrade` key.

## Discover, preview, and execute

```bash
salt-call vcf_upgrade.list_target_versions VCENTER min_bump=ANY
salt-call vcf_upgrade.list_bundle_builds 9.1.0.0 SDDC_MANAGER PATCH
salt-call vcf_upgrade.run dry_run=true
salt-call state.single vcf_upgrade.upgraded name=management-upgrade test=true
salt-call state.single vcf_upgrade.upgraded name=management-upgrade
```

Release discovery includes patch versions by default. Pass `min_bump=MAJOR_OR_MINOR` to filter them out. It does not establish a supported upgrade
path; confirm that against the source and target release documentation.
Pass both the component and image type to `list_bundle_builds`, `download_bundle`,
and `plan`. Use the exact image type advertised by the depot. Upgrade workflows
request `PATCH` for the component being upgraded.

The state downloads the selected bundle, creates the upgrade, polls completion,
and verifies inventory against the bundle's **per-component** target version.
It rejects ambiguous builds, unrelated HOST clusters, and failed prechecks.
Read-only states and dry runs submit no upgrades. A dry run
still needs API access and valid configuration; it does not run actual prechecks.

SDDC Manager creation uses `draftMode=false` and commits execution timing
immediately. Calling `create_upgrade` or its state for SDDC Manager can start
the upgrade, so `upgraded`/`sequence_completed` run and enforce the check-set
precheck *before* creating it; a failed precheck blocks creation, and a rerun
starts a fresh precheck. NSX, vCenter, and HOST use drafts, check-set selection
and polling, then execution. `execute_upgrade` is an explicit low-level commit operation;
use `upgraded`/`sequence_completed` to enforce the automatic precheck workflow.

## Explicit component sequencing

Set `saltext.vcf:vcf_upgrade:sequence` to the order approved for your release
and environment. There is no implicit whole-VCF sequence. Each entry can use
its own `target_build`, `domain_id`, and `options`.

```yaml
saltext.vcf:
  vcf_upgrade:
    sequence:
      - type: NSX_T_MANAGER
        target_build: "9.1.0-12345678"
        options:
          nsx_mp_upgrade: true
          nsx_datapath_appliance_upgrade: false
      - type: VCENTER
        target_build: "9.1.0-12345678"
        options:
          vcenter_upgrade_mechanism: InPlace
      - type: HOST
        target_build: "9.1.0-12345678"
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
using SDDC Manager inventory. The SLS skips unconfigured components, components without
a matching upgrade bundle, components absent from the domain and components already at
the target. A rerun resumes where the last run stopped. The
HOST SLS resolves the ESXi image version from the selected HOST bundle unless the cluster
specifies `esx_version`. It imports the image before creating the upgrade draft. See the
[formula configuration](../../vcf-infra/vcf-upgrade/README.md#esxi-image-configuration).

`schedule_for_later` requires a timestamp;
monitoring remains bounded by `upgrade_timeout_seconds`, so a distant schedule
can time out locally without cancelling the remote upgrade.

## Resume and recovery

Rerun with the same endpoint, domain, target and options. The workflow queries upgrade
history and check sets before submitting work. It resumes a matching draft or active
upgrade and verifies completed upgrades against inventory. Inspect the reported remote
IDs in SDDC Manager if the resource scope, task outcome or matching operation is ambiguous.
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
