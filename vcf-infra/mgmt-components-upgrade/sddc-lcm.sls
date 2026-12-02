{# SDDC lifecycle mgmt (SDDC LCM): validate -> precheck -> upgrade -> report. Run alone with
   state.apply mgmt-components-upgrade.sddc-lcm, or as part of the full ordered upgrade. #}
{% from "mgmt-components-upgrade/component.jinja" import component with context %}
{{ component("sddc-lcm", "VCF_SDDC_LCM") }}
