from unittest.mock import Mock

import pytest

from saltext.vcf.clients.vcf_upgrade import VcfUpgradeProvider
from saltext.vcf.utils.vcf_upgrade_orchestrator import VcfUpgradeOrchestrator
from saltext.vcf.utils.vcf_upgrade_transport import CommandExecutionError


def test_personality_lookup_uses_all_pages():
    provider = VcfUpgradeProvider("manager.test", "user", "secret")
    provider.client.get = Mock(side_effect=[
        {"elements": [{"personalityName": "other", "personalityId": "p1"}], "pageMetadata": {"totalPages": 2}},
        {"elements": [{"personalityName": "desired", "personalityId": "p2"}], "pageMetadata": {"totalPages": 2}},
    ])
    assert provider.find_personality("desired") == "p2"
    provider.client.get.assert_called_with("/v1/personalities", params={"pageNumber": 1})


def test_duplicate_personality_name_fails():
    provider = VcfUpgradeProvider("manager.test", "user", "secret")
    provider.client = Mock()
    provider.client.elements.return_value = [
        {"personalityName": "desired", "personalityId": "p1"},
        {"personalityName": "desired", "personalityId": "p2"},
    ]
    with pytest.raises(CommandExecutionError, match="Multiple personalities"):
        provider.find_personality("desired")


@pytest.mark.parametrize("options,lookup", [
    ({"personality_name": "desired"}, True),
    ({"personality_name": "ignored", "personality_id": "explicit"}, False),
])
def test_personality_is_resolved_before_host_operations(options, lookup):
    provider = Mock()
    provider.resolve_domain_id.return_value = "domain"
    provider.find_personality.return_value = "resolved"
    provider.resolve_upgrade_resource.side_effect = RuntimeError("selected")
    orch = VcfUpgradeOrchestrator(provider)
    with pytest.raises(RuntimeError, match="selected"):
        orch._sequence([{"type": "HOST", "target_version": "9.0.0-123",
                         "options": {"cluster_id": "cluster", **options}}],
                       domain_id="domain", stage="validate")
    assert provider.find_personality.called is lookup
    provider.resolve_upgrade_resource.assert_called_once_with("domain", "HOST", "cluster")


@pytest.mark.parametrize("name", ["missing", "", " "])
def test_missing_personality_fails_before_host_operations(name):
    provider = Mock()
    provider.resolve_domain_id.return_value = "domain"
    provider.find_personality.return_value = None
    orch = VcfUpgradeOrchestrator(provider)
    with pytest.raises(CommandExecutionError):
        orch._sequence([{"type": "HOST", "target_version": "9.0.0-123",
                         "options": {"cluster_id": "cluster", "personality_name": name}}],
                       domain_id="domain", stage="validate")
    provider.resolve_upgrade_resource.assert_not_called()
