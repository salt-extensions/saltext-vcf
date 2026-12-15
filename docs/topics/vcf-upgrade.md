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
    # Illustrative release and component build; replace with supported values.
    target_release: "9.0.0.0"
    sequence:
      - type: SDDC_MANAGER
        target_version: "9.0.0-24703748"
    domain_name: example-management-domain
    schedule_for_later: false # Immediate execution
    lifecycle:
      bundle_timeout_seconds: 14400
      precheck_timeout_seconds: 7200
      upgrade_timeout_seconds: 43200
      poll_interval_seconds: 60
```

All execution functions accept `profile=<name>` to select the existing
`saltext.vcf:profiles:<name>:sddc_manager` connection. Upgrade settings remain
under the common `saltext.vcf:vcf_upgrade` key. Wherever the upgrade spec accepts
`domain_id`, it also accepts `domain_name` in the same mapping. Use the exact name
shown in SDDC Manager. `domain_id` wins when both keys are set in the same mapping.
Set `target_version=latest` in a
component call or `target_version: latest` on a sequence entry to select the newest matching depot
bundle. A workflow resumes a matching unfinished upgrade before selecting a new
bundle. An omitted target fails validation in direct Python calls; the formula
supplies `latest` from its defaults when no target is configured.

## Discover available versions

With the SDDC Manager connection configured, list newer compatible release
candidates for the selected component and domain:

```bash
salt-call vcf_upgrade.list_target_versions SDDC_MANAGER \
  domain_name=example-management-domain
```

Choose a returned release and list its exact PATCH bundle versions. The release
below is illustrative; replace it with the release you want to inspect:

```bash
salt-call vcf_upgrade.list_bundle_builds 9.1.0.0 SDDC_MANAGER PATCH
```

Copy the returned version/build string into `target_version` on the matching
`saltext.vcf:vcf_upgrade:sequence` entry. If the output includes `(released YYYY-MM-DD)`,
omit that annotation:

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
request `PATCH` for the component being upgraded.

## Preview and execute

After setting the selected target in pillar, preview the workflow before executing:

```bash
salt-call vcf_upgrade.run dry_run=true
salt-call state.single vcf_upgrade.upgraded name=management-upgrade test=true
salt-call state.single vcf_upgrade.upgraded name=management-upgrade
```

The state downloads the selected bundle, creates the upgrade, polls completion,
and verifies inventory against the bundle's **per-component** target version.
It rejects ambiguous builds, unrelated HOST clusters, and failed prechecks.
Read-only states and dry runs submit no upgrades. A dry run
still needs API access and valid configuration; it does not run actual prechecks.

SDDC Manager upgrades use direct submission. The workflow runs prechecks before
submitting them. NSX, vCenter and HOST use drafts and prechecks before execution.

`execute_upgrade` verifies that the upgrade ID matches the requested component,
domain and resolved build, then runs or verifies its prechecks before committing the
draft. Provide those values through the call or the existing upgrade pillar. A
precheck-only operation and draft creation can omit execution timing.

## Prepare the domain release

`target_release` is the domain's VCF release (for example `9.0.0.0`), without a
component build. Each sequence entry's `target_version` remains its component's
exact build or explicit `latest`. Neither value is inferred from the other.
There is no default release or component target.

Before component prechecks, explicitly prepare the selected domain:

```bash
salt-call state.apply vcf-upgrade.domain-release test=true
salt-call state.apply vcf-upgrade.domain-release
```

The standalone SLS reads `target_release`, `domain_id`/`domain_name`, and `profile`
from the existing upgrade mapping. It is not included automatically by component
or full-upgrade SLS files. The equivalent execution call is:

```bash
salt-call vcf_upgrade.prepare_domain_release target_release=9.0.0.0 domain_name=example-workload-domain
```

Preparation validates the release, polls the validation result, saves the target
only after successful validation, and verifies it through GET. It does not start
an upgrade. A matching release is unchanged; conflicting releases and partial
plans require operator review. Existing customizations on a matching release are
preserved. New targets that could affect other NSX-associated domains are rejected.
Test mode only reads inventory and the saved plan; it does not submit validation.

A fresh component submission requires its exact bundle to be `AVAILABLE` for the
selected domain in `/v1/system/upgradables` after download. A downloaded PATCH can
still be inapplicable. A saved target does not guarantee that NSX is next; follow
the server's upgrade sequence. Existing upgrades resume without this new-submission
gate. SDDC Manager's own upgrade retains its separate bootstrap behavior.

## Explicit component sequencing

List the components approved for your release and environment in
`saltext.vcf:vcf_upgrade:sequence`. The formula lists the full component order by default, but every enabled entry
requires its own explicit exact build or `latest` before it can run. Override
`sequence` with the approved components and their individual targets. There is no
enclosing `target_version` fallback. Direct component calls require an explicit
`target_version` argument. A sequence entry with either
`domain_id` or `domain_name` uses its own selector. Entries with neither inherit the selector
from `vcf_upgrade`.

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
        domain_name: example-workload-domain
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
using SDDC Manager inventory. The SLS can skip unconfigured components, missing
bundles, and components already at the target. If an upgrade targets SDDC Manager,
NSX, or vCenter, validation must resolve that appliance in the selected domain.
A rerun resumes where the last run stopped. The
HOST SLS resolves the ESXi image version from the selected HOST bundle unless the cluster
specifies `esx_version`. It imports the image before creating the upgrade draft. See the
[formula configuration](../../vcf-infra/vcf-upgrade/README.md#esxi-image-configuration).

Set `schedule_for_later: false` to approve an immediate start. For a scheduled
start, set `schedule_for_later: true` and supply a future, timezone-qualified
`scheduled_timestamp`. Monitoring remains bounded by `upgrade_timeout_seconds`,
so a distant schedule can time out locally while the remote upgrade remains scheduled.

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
