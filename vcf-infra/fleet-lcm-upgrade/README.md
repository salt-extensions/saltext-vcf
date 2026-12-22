# fleet-lcm-upgrade

Upgrades the Fleet Lifecycle (`FLEET_LCM`) service from VCF Operations: readiness check, plan
configuration, apply and report.

## Tracking progress from the master

Every state fires an event to the master's event bus when it starts and when it ends:

    vcf/fleet-lcm-upgrade/<step>/start
    vcf/fleet-lcm-upgrade/<step>/end

`<step>` is `ready`, `plan`, `upgrade`, `report` (and `full-upgrade` / `depot-sync` for those states).

    salt-run state.event tagmatch='vcf/fleet-lcm-upgrade/*' pretty=True

The event body (under `data`) has `workflow`, `state_id`, `step`, `phase`, `component_type`
(`VCF_FLEET_LCM`), `timestamp`, and on `end` also `result` (True, False, or None), `changed`,
`comment`, `duration` and a `data` summary with `current_version`, `target_version` and the task's
`task_id` / `status`. A failed step has `result: false` and the error in `comment`; the steps after
it never start. The management components workflow uses the same event format
(`vcf/mgmt-upgrade/...`), so `tagmatch='vcf/*'` follows both.

Events are not sent in test mode. Set `upgrade.events: false` in the pillar to turn them off.
Sending an event never fails a state (for example when there is no master).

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
