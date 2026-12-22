{# VODAP (Real-time metrics): validate -> precheck -> upgrade -> report. Run alone with
   state.apply mgmt-components-upgrade.vodap, or as part of the full ordered upgrade. #}
{% from "mgmt-components-upgrade/component.jinja" import component with context %}
{{ component("vodap", "OPS_DATA_PLATFORM") }}
