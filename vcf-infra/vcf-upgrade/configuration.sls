{% from "vcf-upgrade/map.jinja" import cfg with context %}

vcf-upgrade-configuration:
  vcf_upgrade.configuration_reconciled:
    - domain_id: {{ cfg.get('domain_id') | tojson }}
    - domain_name: {{ cfg.get('domain_name') | tojson }}
    - profile: {{ cfg.get('profile') | tojson }}
