{# ESX host upgrade. Each selected cluster imports its vCenter image before the upgrade steps.
   Run alone with state.apply vcf-upgrade.host, or as part of the full ordered upgrade. #}
{% from "vcf-upgrade/component.jinja" import component with context %}
{{ component("host", "HOST") }}
