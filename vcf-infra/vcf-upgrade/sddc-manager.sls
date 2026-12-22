{# SDDC Manager upgrade. Run alone with state.apply vcf-upgrade.sddc-manager, or as part of the full ordered
   upgrade. Skipped when not configured, absent from the domain, or already at the target. #}
{% from "vcf-upgrade/component.jinja" import component with context %}
{{ component("sddc-manager", "SDDC_MANAGER") }}
