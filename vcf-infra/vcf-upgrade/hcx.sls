{# HCX upgrade. Run alone with state.apply vcf-upgrade.hcx, or as part of the full ordered
   upgrade. Skipped when not configured, absent from the domain, or already at the target. #}
{% from "vcf-upgrade/component.jinja" import component with context %}
{{ component("hcx", "HCX") }}
