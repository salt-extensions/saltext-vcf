{# LOGS: validate -> precheck -> upgrade -> report. Run alone with
   state.apply mgmt-components-upgrade.ops-logs, or as part of the full ordered upgrade. #}
{% from "mgmt-components-upgrade/component.jinja" import component with context %}
{{ component("ops-logs", "OPS_LOGS") }}
