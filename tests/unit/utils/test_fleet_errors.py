"""Tests for utils.fleet_errors."""

from saltext.vcf.utils.fleet_errors import extract_issues
from saltext.vcf.utils.fleet_errors import format_error_body
from saltext.vcf.utils.fleet_errors import format_issues
from saltext.vcf.utils.fleet_errors import message_text
from saltext.vcf.utils.fleet_errors import parse_error_body

PRECHECK_RESULT = {
    "status": "FAILED",
    "precheckGroups": [
        {
            "id": "HEALTH",
            "name": {"defaultMessage": "Health"},
            "status": "FAILED",
            "prechecks": [
                {
                    "id": "DISK",
                    "name": {"localizedMessage": "Disk space"},
                    "status": "FAILED",
                    "resourceName": "ops-node-1",
                    "issue": {
                        "id": "VCF-1",
                        "type": "ERROR",
                        "message": {"localizedMessage": "Only 3 GB free"},
                        "resolution": {"defaultMessage": "Free at least 10 GB"},
                    },
                },
                {"id": "PING", "name": {"defaultMessage": "Ping"}, "status": "SUCCEEDED"},
                {
                    "id": "CERT",
                    "name": {"defaultMessage": "Certificate"},
                    "status": "SUCCEEDED",
                    "issue": {
                        "id": "VCF-2",
                        "type": "WARN",
                        "message": {"defaultMessage": "Expires in 20 days"},
                    },
                },
            ],
        }
    ],
}


def test_message_text_handles_localizable_plain_and_missing():
    assert message_text({"localizedMessage": "L", "defaultMessage": "D"}) == "L"
    assert message_text({"defaultMessage": "D"}) == "D"
    assert message_text("plain") == "plain"
    assert message_text(None) is None and message_text({}) is None and message_text(5) is None


def test_failed_precheck_is_extracted_with_resolution_and_passing_checks_are_not():
    issues = extract_issues(PRECHECK_RESULT, "VCF Operations")
    errors = [i for i in issues if i["severity"] == "ERROR"]
    assert errors == [
        {
            "source": "VCF Operations",
            "severity": "ERROR",
            "check": "Disk space",
            "resource": "ops-node-1",
            "status": "FAILED",
            "id": "VCF-1",
            "message": "Only 3 GB free",
            "resolution": "Free at least 10 GB",
        }
    ]
    assert [i["message"] for i in issues if i["severity"] == "WARN"] == ["Expires in 20 days"]
    assert not any(i.get("check") == "Ping" for i in issues)


def test_plan_component_messages_and_task_errors_are_extracted():
    plan_component = {
        "messages": [
            {"level": "INFO", "message": {"defaultMessage": "fine"}},
            {"level": "ERROR", "message": {"localizedMessage": "Depends on OPS"}},
        ]
    }
    assert [i["message"] for i in extract_issues(plan_component, "VSP")] == ["Depends on OPS"]
    task = {"status": "FAILED", "name": "T", "id": "t1", "detail": "Appliance out of memory"}
    assert [i["message"] for i in extract_issues(task, "OPS")] == ["Appliance out of memory"]


def test_a_failed_check_without_issue_text_is_still_reported_and_duplicates_collapse():
    node = [
        {"id": "NTP", "name": {"defaultMessage": "NTP sync"}, "status": "FAILED"},
        {"id": "NTP", "name": {"defaultMessage": "NTP sync"}, "status": "FAILED"},
    ]
    issues = extract_issues(node, "SALT")
    assert (
        len(issues) == 1 and issues[0]["check"] == "NTP sync" and "FAILED" in issues[0]["message"]
    )


def test_nothing_found_in_a_healthy_or_empty_payload():
    assert extract_issues({"status": "SUCCEEDED", "name": "x"}) == []
    assert extract_issues(None) == [] and extract_issues("text") == []


def test_format_issues_is_readable_and_limited():
    issues = extract_issues(PRECHECK_RESULT, "VCF Operations")
    text = format_issues(issues)
    assert (
        "[ERROR] VCF Operations / Disk space: Only 3 GB free (resource: ops-node-1) -> Free at least 10 GB"
        in text
    )
    many = [{"severity": "ERROR", "message": f"m{i}"} for i in range(5)]
    assert format_issues(many, limit=2).splitlines()[-1].startswith("  - ... and 3 more")


def test_http_error_body_is_condensed_to_one_line():
    body = (
        '{"code":"VCF_LCM_403_FORBIDDEN","message":{"defaultMessage":"Access forbidden"},'
        '"resolution":{"defaultMessage":"Ensure you have the necessary permissions"},'
        '"referenceId":"F89DBE8B","detail":"VCF_FLEET_ADMIN role is not authorized"}'
    )
    parsed = parse_error_body(body)
    assert parsed["reference_id"] == "F89DBE8B"
    assert format_error_body(parsed) == (
        "VCF_LCM_403_FORBIDDEN: VCF_FLEET_ADMIN role is not authorized"
        " | resolution: Ensure you have the necessary permissions | referenceId: F89DBE8B"
    )
    assert parse_error_body("<html>502</html>") is None and parse_error_body('["x"]') is None
