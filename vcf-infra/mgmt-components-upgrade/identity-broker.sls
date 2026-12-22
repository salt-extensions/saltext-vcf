{# Identity Broker mgmt: validate -> precheck -> upgrade -> report. Run alone with
   state.apply mgmt-components-upgrade.identity-broker, or as part of the full ordered upgrade. #}
{% from "mgmt-components-upgrade/component.jinja" import component with context %}
{{ component("identity-broker", "VIDB") }}
