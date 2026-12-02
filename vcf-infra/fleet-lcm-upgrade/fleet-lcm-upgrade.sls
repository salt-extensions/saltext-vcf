{% from "fleet-lcm-upgrade/map.jinja" import cfg with context %}
{% set conn = cfg.connection %}
{% set up = cfg.upgrade %}

fleet-lcm-depot-synced:
  vcf_fleet_lcm.depot_synced:
    - host: {{ conn.host | tojson }}
    - ops_host: {{ conn.ops_host | tojson }}
    - username: {{ conn.username | tojson }}
    - password: {{ conn.password | tojson }}
    - verify_ssl: {{ conn.verify_ssl | tojson }}
    - poll_interval_seconds: {{ up.poll_interval_seconds }}

fleet-lcm-ready:
  vcf_fleet_lcm.ready_validated:
    - host: {{ conn.host }}
    - ops_host: {{ conn.ops_host }}
    - username: {{ conn.username }}
    - password: {{ conn.password }}
    - verify_ssl: {{ conn.verify_ssl }}
    {% if up.target_version %}
    - target_version: {{ up.target_version }}
    {% endif %}
    - require:
      - vcf_fleet_lcm: fleet-lcm-depot-synced

notify-fleet-lcm-ready:
  event.send:
    - name: custom/gchat/step_progress
    - data:
        step: "Step 1/4: Fleet LCM Readiness Validated"
        status: "Completed"
        details: "Host: {{ conn.host }}{% if up.target_version %} | Target: {{ up.target_version }}{% endif %}"
    - require:
      - vcf_fleet_lcm: fleet-lcm-ready

notify-fleet-lcm-ready-failed:
  event.send:
    - name: custom/gchat/step_progress
    - data:
        step: "Step 1/4: Fleet LCM Readiness Validation"
        status: "Failed"
        details: "Host: {{ conn.host }}{% if up.target_version %} | Target: {{ up.target_version }}{% endif %} | Check minion job output for error details."
    - onfail:
      - vcf_fleet_lcm: fleet-lcm-ready

fleet-lcm-plan-configured:
  vcf_fleet_lcm.plan_configured:
    - host: {{ conn.host }}
    - ops_host: {{ conn.ops_host }}
    - username: {{ conn.username }}
    - password: {{ conn.password }}
    - verify_ssl: {{ conn.verify_ssl }}
    {% if up.target_version %}
    - target_version: {{ up.target_version }}
    {% endif %}
    - timeout_seconds: {{ up.plan_timeout_seconds }}
    - poll_interval_seconds: {{ up.poll_interval_seconds }}
    - require:
      - event: notify-fleet-lcm-ready

notify-fleet-lcm-plan-configured:
  event.send:
    - name: custom/gchat/step_progress
    - data:
        step: "Step 2/4: Fleet LCM Upgrade Plan Configured"
        status: "Completed"
        details: "Host: {{ conn.host }}{% if up.target_version %} | Target: {{ up.target_version }}{% endif %}"
    - require:
      - vcf_fleet_lcm: fleet-lcm-plan-configured

notify-fleet-lcm-plan-configured-failed:
  event.send:
    - name: custom/gchat/step_progress
    - data:
        step: "Step 2/4: Fleet LCM Upgrade Plan Configuration"
        status: "Failed"
        details: "Host: {{ conn.host }}{% if up.target_version %} | Target: {{ up.target_version }}{% endif %} | Check minion job output for error details."
    - onfail:
      - vcf_fleet_lcm: fleet-lcm-plan-configured

fleet-lcm-upgrade-applied:
  vcf_fleet_lcm.upgrade_applied:
    - host: {{ conn.host }}
    - ops_host: {{ conn.ops_host }}
    - username: {{ conn.username }}
    - password: {{ conn.password }}
    - verify_ssl: {{ conn.verify_ssl }}
    {% if up.target_version %}
    - target_version: {{ up.target_version }}
    {% endif %}
    - timeout_seconds: {{ up.apply_timeout_seconds }}
    - poll_interval_seconds: {{ up.poll_interval_seconds }}
    - require:
      - event: notify-fleet-lcm-plan-configured

notify-fleet-lcm-upgrade-applied:
  event.send:
    - name: custom/gchat/step_progress
    - data:
        step: "Step 3/4: Fleet LCM Upgrade Applied"
        status: "Completed"
        details: "Host: {{ conn.host }}{% if up.target_version %} | Target: {{ up.target_version }}{% endif %}"
    - require:
      - vcf_fleet_lcm: fleet-lcm-upgrade-applied

notify-fleet-lcm-upgrade-applied-failed:
  event.send:
    - name: custom/gchat/step_progress
    - data:
        step: "Step 3/4: Fleet LCM Upgrade Application"
        status: "Failed"
        details: "Host: {{ conn.host }}{% if up.target_version %} | Target: {{ up.target_version }}{% endif %} | Check minion job output for error details."
    - onfail:
      - vcf_fleet_lcm: fleet-lcm-upgrade-applied

fleet-lcm-report:
  vcf_fleet_lcm.reported:
    - host: {{ conn.host }}
    - ops_host: {{ conn.ops_host }}
    - username: {{ conn.username }}
    - password: {{ conn.password }}
    - verify_ssl: {{ conn.verify_ssl }}
    - require:
      - event: notify-fleet-lcm-upgrade-applied

notify-fleet-lcm-report:
  event.send:
    - name: custom/gchat/step_progress
    - data:
        step: "Step 4/4: Fleet LCM Upgrade Report Generated"
        status: "Completed"
        details: "Host: {{ conn.host }}{% if up.target_version %} | Target: {{ up.target_version }}{% endif %}"
    - require:
      - vcf_fleet_lcm: fleet-lcm-report

notify-fleet-lcm-report-failed:
  event.send:
    - name: custom/gchat/step_progress
    - data:
        step: "Step 4/4: Fleet LCM Upgrade Report Generation"
        status: "Failed"
        details: "Host: {{ conn.host }}{% if up.target_version %} | Target: {{ up.target_version }}{% endif %} | Check minion job output for error details."
    - onfail:
      - vcf_fleet_lcm: fleet-lcm-report
