{# NSX Edge (datapath; after the ESX hosts) upgrade. Run alone with state.apply vcf-upgrade.nsx-edge, or as part of the full ordered
   upgrade. Skipped when not configured, absent from the domain, or already at the target. #}
{% from "vcf-upgrade/component.jinja" import component with context %}
{{ component("nsx-edge", "NSX_EDGE") }}
