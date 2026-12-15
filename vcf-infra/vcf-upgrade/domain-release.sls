{# Select the domain release explicitly before component prechecks. #}
{% from "vcf-upgrade/map.jinja" import cfg with context %}

vcf-upgrade-domain-release:
  vcf_upgrade.domain_release_prepared:
    - target_release: {{ cfg.get('target_release') | tojson }}
    - domain_id: {{ cfg.get('domain_id') | tojson }}
    - domain_name: {{ cfg.get('domain_name') | tojson }}
    - profile: {{ cfg.get('profile') | tojson }}
