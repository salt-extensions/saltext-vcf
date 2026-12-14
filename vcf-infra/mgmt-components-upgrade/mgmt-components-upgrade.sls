{#- Full ordered upgrade of the VCF management components.

    Each component has its own SLS (validate -> precheck -> upgrade -> report) under
    mgmt-components-upgrade/. They are included here and chained in the mandatory order: a component
    starts only after the previous component's SLS fully succeeded, and the first failure stops the
    run. Re-running resumes from the failed component (finished components are no-ops).

    Run a single component:  state.apply mgmt-components-upgrade.<slug>   (e.g. vcf-ops)
-#}
{% from "mgmt-components-upgrade/map.jinja" import cfg with context %}
{% set conn = cfg.connection %}
{% set up = cfg.upgrade %}

include:
  - mgmt-components-upgrade.sddc-lcm
  - mgmt-components-upgrade.vcf-ops
  - mgmt-components-upgrade.vsp
  - mgmt-components-upgrade.vcfa
  - mgmt-components-upgrade.vcf-networks
  - mgmt-components-upgrade.salt-raas
  - mgmt-components-upgrade.salt-master
  - mgmt-components-upgrade.vodap
  - mgmt-components-upgrade.ops-logs
  - mgmt-components-upgrade.telemetry
  - mgmt-components-upgrade.identity-broker
  - mgmt-components-upgrade.fleet-depot

mgmt-components-upgrade-ready:
  vcf_mgmt_components_upgrade.ready_validated:
    - host: {{ conn.host }}
    - ops_host: {{ conn.ops_host }}
    - username: {{ conn.username }}
    - password: {{ conn.password }}
    - verify_ssl: {{ conn.verify_ssl }}
    - events: {{ up.events }}
    {% if up.target_version %}
    - target_version: {{ up.target_version }}
    {% endif %}
    {% if up.plan_id %}
    - plan_id: {{ up.plan_id }}
    {% endif %}

# Select the latest version first, as choosing it in the VCF Operations UI does (Build > Lifecycle >
# VCF Management > Upgrade): the plan is patched to the latest release and must be READY on it before
# any component starts.
mgmt-components-upgrade-version-selected:
  vcf_mgmt_components_upgrade.latest_version_selected:
    - host: {{ conn.host }}
    - ops_host: {{ conn.ops_host }}
    - username: {{ conn.username }}
    - password: {{ conn.password }}
    - verify_ssl: {{ conn.verify_ssl }}
    - events: {{ up.events }}
    - force: {{ up.reselect_latest }}
    - include_existing: {{ up.include_existing_components }}
    {% if up.target_version %}
    - target_version: {{ up.target_version }}
    {% endif %}
    {% if up.plan_id %}
    - plan_id: {{ up.plan_id }}
    {% endif %}
    - timeout_seconds: {{ up.plan_timeout_seconds }}
    - poll_interval_seconds: {{ up.poll_interval_seconds }}
    - require:
      - vcf_mgmt_components_upgrade: mgmt-components-upgrade-ready

# Chain the components in the mandatory order. The first one waits for the version selection; each other one
# waits for the whole SLS of the component before it.
extend:
  mgmt-upgrade-sddc-lcm-validate:
    vcf_mgmt_components_upgrade.component_validated:
      - require:
        - vcf_mgmt_components_upgrade: mgmt-components-upgrade-version-selected
  mgmt-upgrade-vcf-ops-validate:
    vcf_mgmt_components_upgrade.component_validated:
      - require:
        - sls: mgmt-components-upgrade.sddc-lcm
  mgmt-upgrade-vsp-validate:
    vcf_mgmt_components_upgrade.component_validated:
      - require:
        - sls: mgmt-components-upgrade.vcf-ops
  mgmt-upgrade-vcfa-validate:
    vcf_mgmt_components_upgrade.component_validated:
      - require:
        - sls: mgmt-components-upgrade.vsp
  mgmt-upgrade-vcf-networks-validate:
    vcf_mgmt_components_upgrade.component_validated:
      - require:
        - sls: mgmt-components-upgrade.vcfa
  mgmt-upgrade-salt-raas-validate:
    vcf_mgmt_components_upgrade.component_validated:
      - require:
        - sls: mgmt-components-upgrade.vcf-networks
  mgmt-upgrade-salt-master-validate:
    vcf_mgmt_components_upgrade.component_validated:
      - require:
        - sls: mgmt-components-upgrade.salt-raas
  mgmt-upgrade-vodap-validate:
    vcf_mgmt_components_upgrade.component_validated:
      - require:
        - sls: mgmt-components-upgrade.salt-master
  mgmt-upgrade-ops-logs-validate:
    vcf_mgmt_components_upgrade.component_validated:
      - require:
        - sls: mgmt-components-upgrade.vodap
  mgmt-upgrade-telemetry-validate:
    vcf_mgmt_components_upgrade.component_validated:
      - require:
        - sls: mgmt-components-upgrade.ops-logs
  mgmt-upgrade-identity-broker-validate:
    vcf_mgmt_components_upgrade.component_validated:
      - require:
        - sls: mgmt-components-upgrade.telemetry
  mgmt-upgrade-fleet-depot-validate:
    vcf_mgmt_components_upgrade.component_validated:
      - require:
        - sls: mgmt-components-upgrade.identity-broker

mgmt-components-upgrade-report:
  vcf_mgmt_components_upgrade.reported:
    - host: {{ conn.host }}
    - ops_host: {{ conn.ops_host }}
    - username: {{ conn.username }}
    - password: {{ conn.password }}
    - verify_ssl: {{ conn.verify_ssl }}
    - events: {{ up.events }}
    {% if up.plan_id %}
    - plan_id: {{ up.plan_id }}
    {% endif %}
    - require:
      - sls: mgmt-components-upgrade.fleet-depot
