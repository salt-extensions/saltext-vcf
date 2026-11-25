# mgmt-components-upgrade

Upgrades the VCF management components from VCF Operations through Fleet Lifecycle, one component at
a time in a fixed order. `mgmt-components-upgrade.sls` includes one SLS per component (validate,
precheck, upgrade, report) and chains them. Run a single component with
`state.apply mgmt-components-upgrade.<slug>`.

## It starts by selecting the latest version

Before any component is touched, the first state (`mgmt-components-upgrade-version-selected`) selects
the latest release on the upgrade plan, which is what choosing the version in the VCF Operations UI
(Build > Lifecycle > VCF Management > Upgrade) does and what `select-latest-version-vcf-ops.sh` scripts:
it finds the upgrade plan, takes the latest release from `target-versions` (the highest version number,
whatever order the appliance lists them in), builds the desired software (every component at its newest
version), PATCHes the plan, and waits until the plan is `READY` on that release. Only then does the
first component start, so the plan statuses the component steps rely on are current.

- The selection is submitted even when the plan already targets the release, as the UI does. Set
  `upgrade.reselect_latest: false` to leave an up-to-date plan alone. If the appliance refuses a redundant
  re-selection (HTTP 4xx) that is tolerated, because the plan already targets the release; a refusal when
  the plan does not yet target it stops the run.
- Like the script ("Set to latest versions"), the plan keeps every component it already lists: release
  components go to their highest version, the others stay at the plan's version. If the appliance
  answers 403 to that (`VCF_FLEET_ADMIN` may not target some types) the selection is retried with the
  release's components only. `upgrade.include_existing_components: false` sends only the release's
  components from the start (script: `INCLUDE_EXISTING_COMPONENTS=false`).
- `upgrade.target_version` selects that release instead of the latest, and `upgrade.plan_id` pins the plan.
- `upgrade_vcf_management_components.sh` does the same first (`RESELECT_LATEST=false` to skip it).

## Tracking progress from the master

Every state fires an event to the master's event bus when it starts and when it ends:

    vcf/mgmt-upgrade/<component>/<step>/start
    vcf/mgmt-upgrade/<component>/<step>/end

`<component>` is the componentType in lower case (`vcf_sddc_lcm`, `ops`, `vsp`, ...; `all` for the
plan-level steps), and `<step>` is `ready`, `plan`, `validate`, `precheck`, `upgrade` or `report`.

Watch a run live on the master:

    salt-run state.event tagmatch='vcf/mgmt-upgrade/*' pretty=True

Only the finished steps:

    salt-run state.event tagmatch='vcf/mgmt-upgrade/*/end' pretty=True

The event body (under `data`) has `workflow` (`mgmt-components-upgrade`), `state_id`, `component_type`, `component_index` and
`components_total`, `step`, `phase`, `timestamp`, and on `end` also `result` (True, False, or None),
`changed`, `comment`, `duration` and a small `data` summary (component, target version, plan id,
per-instance task results). A failed step has `result: false` and the error in `comment`; the steps
after it never start, so there is no `start` event for them.

React to events with a master reactor, for example to alert on a failed step (`/etc/salt/master.d/`):

    reactor:
      - 'vcf/mgmt-upgrade/*/*/end':
        - /srv/reactor/mgmt_upgrade_progress.sls

    # /srv/reactor/mgmt_upgrade_progress.sls
    {% if data['data']['result'] == False %}
    notify_failure:
      runner.log.error:   # or any runner/webhook of your choice
        - args:
          - message: "{{ data['data']['state_id'] }} failed: {{ data['data']['comment'] }}"
    {% endif %}

The Fleet Lifecycle upgrade workflow sends the same kind of events (`vcf/fleet-lcm-upgrade/...`); use
`tagmatch='vcf/*'` to follow both.

Events are not sent in test mode. Set `upgrade.events: false` in the pillar to turn them off. Sending
an event never fails a state (for example when there is no master).

## When a step fails

A failed state returns the reason, not just "failed". The state's `comment` names the component, the
step and the task, followed by one line per problem found (the failed precheck with its resolution, the
plan component's error messages, the failed child workflows), for example:

    VCF Operations precheck failed (task 01a1..., status FAILED):
      - [ERROR] VCF Operations / Disk space: Only 3 GB free on /data (resource: ops) -> Free at least 10 GB
      - [ERROR] VCF Operations: NTP is out of sync

The same problems are returned as a list in the state's `changes: errors` (severity, source, check,
resource, message, resolution) and in the `end` progress event as `errors`. HTTP errors from the API
are shown as `CODE: detail | resolution | referenceId`. A wait that times out is reported as a timeout,
not as a failure, because the task may still be running on the appliance.
