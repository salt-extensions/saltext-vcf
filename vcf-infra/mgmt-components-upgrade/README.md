# mgmt-components-upgrade

Upgrades the VCF management components from VCF Operations through Fleet Lifecycle, one component at
a time in a fixed order. `mgmt-components-upgrade.sls` includes one SLS per component (validate,
precheck, upgrade, report) and chains them. Run a single component with
`state.apply mgmt-components-upgrade.<slug>`.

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
