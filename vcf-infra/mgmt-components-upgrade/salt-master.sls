{# Salt Master mgmt: validate -> precheck -> upgrade -> report. Run alone with
   state.apply mgmt-components-upgrade.salt-master, or as part of the full ordered upgrade. #}
{% from "mgmt-components-upgrade/component.jinja" import component with context %}
{{ component("salt-master", "SALT") }}
