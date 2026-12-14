{# Fleet Depot Service (Software depot mgmt): validate -> precheck -> upgrade -> report. Run alone with
   state.apply mgmt-components-upgrade.fleet-depot, or as part of the full ordered upgrade. #}
{% from "mgmt-components-upgrade/component.jinja" import component with context %}
{{ component("fleet-depot", "VCF_FLEET_DEPOT") }}
