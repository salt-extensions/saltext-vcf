{# Management VCF services platform: validate -> precheck -> upgrade -> report. Run alone with
   state.apply mgmt-components-upgrade.vsp, or as part of the full ordered upgrade. #}
{% from "mgmt-components-upgrade/component.jinja" import component with context %}
{{ component("vsp", "VSP") }}
