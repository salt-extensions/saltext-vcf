{# VCF Automation (VCF-A): validate -> precheck -> upgrade -> report. Run alone with
   state.apply mgmt-components-upgrade.vcfa, or as part of the full ordered upgrade. #}
{% from "mgmt-components-upgrade/component.jinja" import component with context %}
{{ component("vcfa", "VCFA") }}
