{# Telemetry mgmt: validate -> precheck -> upgrade -> report. Run alone with
   state.apply mgmt-components-upgrade.telemetry, or as part of the full ordered upgrade. #}
{% from "mgmt-components-upgrade/component.jinja" import component with context %}
{{ component("telemetry", "TELEMETRY_ACCEPTOR") }}
