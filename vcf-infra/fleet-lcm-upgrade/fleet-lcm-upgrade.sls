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
    - events: {{ up.events }}
    {% if up.target_version %}
    - target_version: {{ up.target_version }}
    {% endif %}
    - require:
      - vcf_fleet_lcm: fleet-lcm-depot-synced

fleet-lcm-plan-configured:
  vcf_fleet_lcm.plan_configured:
    - host: {{ conn.host }}
    - ops_host: {{ conn.ops_host }}
    - username: {{ conn.username }}
    - password: {{ conn.password }}
    - verify_ssl: {{ conn.verify_ssl }}
    - events: {{ up.events }}
    {% if up.target_version %}
    - target_version: {{ up.target_version }}
    {% endif %}
    - timeout_seconds: {{ up.plan_timeout_seconds }}
    - poll_interval_seconds: {{ up.poll_interval_seconds }}
    - require:
      - vcf_fleet_lcm: fleet-lcm-ready

fleet-lcm-upgrade-applied:
  vcf_fleet_lcm.upgrade_applied:
    - host: {{ conn.host }}
    - ops_host: {{ conn.ops_host }}
    - username: {{ conn.username }}
    - password: {{ conn.password }}
    - verify_ssl: {{ conn.verify_ssl }}
    - events: {{ up.events }}
    {% if up.target_version %}
    - target_version: {{ up.target_version }}
    {% endif %}
    - timeout_seconds: {{ up.apply_timeout_seconds }}
    - poll_interval_seconds: {{ up.poll_interval_seconds }}
    - require:
      - vcf_fleet_lcm: fleet-lcm-plan-configured

fleet-lcm-report:
  vcf_fleet_lcm.reported:
    - host: {{ conn.host }}
    - ops_host: {{ conn.ops_host }}
    - username: {{ conn.username }}
    - password: {{ conn.password }}
    - verify_ssl: {{ conn.verify_ssl }}
    - events: {{ up.events }}
    - require:
      - vcf_fleet_lcm: fleet-lcm-upgrade-applied
