"""SDDC Manager version selection and per-version upgrade API behaviour."""

from unittest.mock import Mock

import pytest

from saltext.vcf.clients import vcf_upgrade as api
from saltext.vcf.clients import vcf_upgrade_api as versions
from saltext.vcf.utils import vcf_upgrade_transport as transport

ERROR = transport.CommandExecutionError


@pytest.fixture
def provider():
    obj = api.VcfUpgradeProvider("manager.test", "user", "secret")
    obj.client = Mock(base_url="https://manager.test")
    return obj


@pytest.mark.parametrize("host", ["192.0.2.1", "alias.test"])
def test_manager_version_accepts_alias_for_one_manager(provider, host):
    provider.client.base_url = f"https://{host}:443"
    provider.client.elements.return_value = [{"fqdn": "manager.test", "version": "9.0.0.0.123"}]
    assert provider.manager_version() == (9, 0)
    provider.client.elements.assert_called_once_with("/v1/sddc-managers")


def test_manager_version_rejects_ambiguous_alias(provider):
    provider.client.base_url = "https://alias.test"
    provider.client.elements.return_value = [
        {"fqdn": "manager1.test", "version": "9.0.0.0.123"},
        {"fqdn": "manager2.test", "version": "9.1.0.0.456"},
    ]
    with pytest.raises(ERROR, match="Cannot determine SDDC Manager API version"):
        provider.manager_version()


def test_manager_version_prefers_exact_match_in_multiple_managers(provider):
    provider.client.elements.return_value = [
        {"fqdn": "manager.test", "version": "9.0.0.0.123"},
        {"fqdn": "other.test", "version": "9.1.0.0.456"},
    ]
    assert provider.manager_version() == (9, 0)


def test_manager_version_requires_a_version(provider):
    provider.client.elements.return_value = [{"fqdn": "manager.test"}]
    with pytest.raises(ERROR, match="Cannot determine SDDC Manager API version"):
        provider.manager_version()


@pytest.mark.parametrize(
    "version, expected",
    [
        ((9, 1), versions.UpgradeApi91),
        # Versions without their own class use the newest class.
        ((9, 2), versions.UpgradeApi91),
        ((5, 2), versions.UpgradeApi91),
    ],
)
def test_version_selects_api_class(version, expected):
    assert type(versions.for_version(version)) is expected


def test_api_reads_the_manager_version_for_each_use(provider):
    provider.manager_version = Mock(side_effect=[(9, 1), (9, 2)])
    assert type(provider.api) is versions.UpgradeApi91
    assert type(provider.api) is versions.UpgradeApi91


def test_version_classes_implement_the_interface():
    with pytest.raises(TypeError):
        versions.UpgradeApi()  # pylint: disable=abstract-class-instantiated
    for cls in versions.VERSIONS.values():
        # A version class must not inherit from another version class.
        assert cls.__bases__ == (versions.UpgradeApi,)
        cls()
