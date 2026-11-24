{# ESX hosts (one state per configured cluster) upgrade. Run alone with state.apply vcf-upgrade.host, or as part of the full ordered
   upgrade. Skipped when not configured, absent from the domain, or already at the target. #}
{% from "vcf-upgrade/component.jinja" import component with context %}
{{ component("host", "HOST") }}
