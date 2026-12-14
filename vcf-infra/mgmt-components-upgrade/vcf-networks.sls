{# VCF Networks: validate -> precheck -> upgrade -> report. Run alone with
   state.apply mgmt-components-upgrade.vcf-networks, or as part of the full ordered upgrade. #}
{% from "mgmt-components-upgrade/component.jinja" import component with context %}
{{ component("vcf-networks", "OPS_NETWORKS") }}
