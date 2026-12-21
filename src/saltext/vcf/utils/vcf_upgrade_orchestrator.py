"""Serial VCF upgrade orchestration using live SDDC Manager inventory."""

import fcntl
import hashlib
import inspect
import json
import logging
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from saltext.vcf.clients.vcf_upgrade import ACTIVE_UPGRADE
from saltext.vcf.clients.vcf_upgrade import FAIL_PRECHECK
from saltext.vcf.clients.vcf_upgrade import SUCCESS_PRECHECK
from saltext.vcf.clients.vcf_upgrade import SUCCESS_UPGRADE
from saltext.vcf.clients.vcf_upgrade import VcfUpgradeProvider
from saltext.vcf.clients.vcf_upgrade import _component
from saltext.vcf.clients.vcf_upgrade import _id
from saltext.vcf.clients.vcf_upgrade import _precheck_issue_summary
from saltext.vcf.clients.vcf_upgrade import bundle_target_version
from saltext.vcf.clients.vcf_upgrade import validate_schedule
from saltext.vcf.clients.vcf_upgrade import validate_target_version
from saltext.vcf.utils.vcf_upgrade_transport import TRANSIENT_HTTP
from saltext.vcf.utils.vcf_upgrade_transport import CommandExecutionError
from saltext.vcf.utils.vcf_upgrade_transport import SddcConnectionError
from saltext.vcf.utils.vcf_upgrade_transport import SddcHttpError
from saltext.vcf.utils.vcf_upgrade_transport import boolean
from saltext.vcf.utils.vcf_upgrade_transport import poll_settings

# Fixed execution order for a multi-component sequence, whatever order the caller lists.
COMPONENT_ORDER = (
    "SDDC_MANAGER",
    "HCX",
    "NSX_T_MANAGER",
    "VCENTER",
    "HOST",
    "NSX_EDGE",
)

# The host SLS imports its image first. Each component then validates, prechecks, upgrades
# and reports. "all" runs the upgrade workflow using the configured or imported image.
STAGES = ("all", "image", "validate", "precheck", "upgrade", "report", "execute")
PRECHECK_TERMINAL = SUCCESS_PRECHECK | FAIL_PRECHECK
DRAFT_UPGRADE_STATUSES = {"DRAFT", "PENDING"}
EXECUTE_STAGE_STATUSES = ACTIVE_UPGRADE | SUCCESS_UPGRADE | {"DRAFT"}

# SDDC Manager services can restart right after an upgrade; retry read-only validation.
HEALTH_RETRY_ATTEMPTS = 5
HEALTH_RETRY_DELAY_SECONDS = 60

SELECTOR_PAIRS = (("cluster_id", "cluster_name"), ("personality_id", "personality_name"))


@dataclass(frozen=True)
class _SubmissionMode:
    """Keep the provider argument and the effective workflow mode separate."""

    draft_mode: bool | None
    uses_draft: bool


@dataclass(frozen=True)
class _FixedSubmission:
    uses_draft: bool

    def validate(self, draft_mode):
        if draft_mode is not None and draft_mode != self.uses_draft:
            raise CommandExecutionError(
                "SDDC_MANAGER requires direct mode; NSX, HCX and HOST require drafts"
            )

    def resolve(self, _provider, draft_mode):
        return _SubmissionMode(draft_mode, self.uses_draft)

    def check_recovered(self, _submission, _upgrade_id, _status, _stage):
        """Use the shared recovery checks."""


class _VCenterSubmission:
    def validate(self, _draft_mode):
        """Accept either an explicit draft or direct request."""

    def resolve(self, provider, draft_mode):
        if draft_mode is None:
            draft_mode = provider.api.vcenter_draft_mode
        return _SubmissionMode(draft_mode, draft_mode is not False)

    def check_recovered(self, submission, upgrade_id, status, stage):
        if submission.uses_draft:
            return
        if status == "DRAFT":
            raise CommandExecutionError(
                f"VCENTER upgrade {upgrade_id} is a draft; draft_mode=False conflicts with "
                "the existing upgrade"
            )
        if status == "PENDING" and stage == "precheck":
            raise CommandExecutionError(
                f"VCENTER upgrade {upgrade_id} is pending; cannot confirm its precheck state"
            )


_DRAFT_SUBMISSION = _FixedSubmission(uses_draft=True)
_COMPONENT_SUBMISSION = {
    "SDDC_MANAGER": _FixedSubmission(uses_draft=False),
    "VCENTER": _VCenterSubmission(),
}


def layer_options(base, override):
    """Merge options. A selector in ``override`` replaces both of its forms in ``base``."""
    merged = dict(base or {})
    override = override or {}
    for pair in SELECTOR_PAIRS:
        if any(override.get(key) is not None for key in pair):
            for key in pair:
                merged.pop(key, None)
    merged.update(override)
    return merged


class VcfUpgradeOrchestrator:
    def __init__(self, provider, logger=None, *, cachedir="/var/cache/salt/minion"):
        self.provider = provider
        self.log = logger or logging.getLogger(__name__)
        self.lock_dir = Path(cachedir) / "vcf-upgrade-locks"

    @contextmanager
    def manager_lock(self, *, read_only=False):
        if read_only:
            yield
            return
        host = urlsplit(self.provider.client.base_url).hostname.rstrip(".").lower()
        key = hashlib.sha256(host.encode()).hexdigest()
        self.lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Keep the inode after unlocking. Removing it lets simultaneous callers
        # acquire locks on different inodes for the same manager.
        fd = os.open(
            self.lock_dir / f"{key}.lock",
            os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW,
            0o600,
        )
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise CommandExecutionError(
                    f"Another VCF upgrade on this minion is using {host}"
                ) from None
            yield
        finally:
            os.close(fd)

    @staticmethod
    def result(_changed, comment, **data):
        data.pop("changed", None)
        return {"changed": bool(_changed), "comment": comment, "data": data}

    def _sync_depot(self, timeout, interval):
        self.log.info("Syncing the SDDC Manager depot before looking for bundles")
        return self.provider.sync_depot(timeout, interval)

    def bundle_downloaded(
        self,
        component_type,
        target_version,
        wait=True,
        timeout=14400,
        interval=60,
        dry_run=False,
        sync_depot=False,
        *,
        image_type,
        bundle=None,
    ):
        component_type = _component(component_type)
        validate_target_version(target_version)
        poll_settings(timeout, interval)
        dry_run, wait = boolean(dry_run), boolean(wait)
        if boolean(sync_depot) and not dry_run:
            self._sync_depot(3600, interval)
        if bundle is None:
            bundle = self.provider.find_bundle(
                component_type, target_version, image_type=image_type
            )
        if not bundle:
            raise CommandExecutionError("No matching bundle found")
        if bundle.get("downloadStatus") == "SUCCESSFUL":
            return self.result(
                False,
                "VCF upgrade bundle already downloaded",
                bundleId=bundle["id"],
                version=bundle.get("version"),
                downloadStatus="SUCCESSFUL",
            )
        if dry_run:
            return self.result(
                True, "VCF upgrade bundle would be downloaded", bundleId=bundle["id"]
            )
        data = self.provider.ensure_bundle_download(
            component_type, target_version, image_type=image_type, bundle=bundle
        )
        changed = data.get("changed", False)
        if wait and data.get("downloadStatus") != "SUCCESSFUL":
            data.update(self.provider.wait_bundle(data["bundleId"], timeout, interval))
        return self.result(
            changed,
            "VCF upgrade bundle ready" if wait else "Bundle download submitted",
            **data,
        )

    def upgrade_created(self, **kwargs):
        dry = boolean(kwargs.pop("dry_run", False))
        # Raw creation is imperative; declarative states call sequence/full_upgrade.
        if dry:
            return self.result(True, "VCF upgrade would be created", **kwargs)
        return self.result(True, "VCF upgrade created", **self.provider.create_upgrade(**kwargs))

    def upgrade_monitored(self, upgrade_id, timeout=43200, interval=60):
        return self.result(
            False,
            "VCF upgrade completed",
            **self.provider.wait_upgrade(upgrade_id, timeout, interval),
        )

    def _health(self, plan, ctype, options):
        # An NSX run without the datapath phase stops before FINALIZE_UPGRADE, so the cluster
        # still reports the pre-upgrade system version.
        mp_only = ctype == "NSX_T_MANAGER" and not boolean(
            options.get("nsx_datapath_appliance_upgrade", False)
        )
        for attempt in range(1, HEALTH_RETRY_ATTEMPTS + 1):
            try:
                health = self.provider.validate_post_upgrade(
                    plan["domainId"],
                    ctype,
                    plan["targetVersion"],
                    bundle_id=plan["bundleId"],
                    cluster_id=options.get("cluster_id"),
                    check_version=not mp_only,
                )
                break
            except (SddcConnectionError, SddcHttpError) as exc:
                transient = (
                    isinstance(exc, SddcConnectionError) or exc.status_code in TRANSIENT_HTTP
                )
                if not transient or attempt == HEALTH_RETRY_ATTEMPTS:
                    raise
                self.log.warning(
                    "Post-upgrade validation unreachable (attempt %s/%s): %s",
                    attempt,
                    HEALTH_RETRY_ATTEMPTS,
                    exc,
                )
                time.sleep(HEALTH_RETRY_DELAY_SECONDS)
        if not health.get("healthy"):
            raise CommandExecutionError(
                f"Post-upgrade inventory validation failed for {ctype}: "
                f"versions={health.get('componentVersions')} "
                f"expected={health.get('expectedVersion')} "
                f"domainStatus={health.get('domainStatus')}"
            )
        return health

    def _precheck(self, uid, plan, ctype, life):
        args = (uid, plan["domainId"], plan["bundleId"], ctype)
        check_resource = None if ctype in {"HOST", "HCX"} else plan["resourceId"]
        check = self.provider.find_precheck(*args, resource_id=check_resource)
        if check:
            previous = self.provider.precheck_status(check)
            if previous["failed"] and previous["status"] in PRECHECK_TERMINAL:
                check = None
        changed = not check
        if not check:
            check = self.provider.start_precheck(*args, resource_id=check_resource)["checkSetId"]
        result = self.provider.wait_precheck(
            check,
            life["precheck_timeout_seconds"],
            life["poll_interval_seconds"],
            False,
        )
        if result.get("failed"):
            detail = _precheck_issue_summary(result.get("issues"))
            raise CommandExecutionError(f"Precheck failed ({check}): {detail}")
        return changed

    @staticmethod
    def _host_personality(remote, personality):
        if not remote:
            return personality
        ids = {
            (r.get("personalitySpec") or {}).get("personalityId")
            for r in remote.get("resourceUpgradeSpecs", [])
        }
        if len(ids) != 1 or not all(ids) or (personality and personality not in ids):
            raise CommandExecutionError(
                f"Cannot confirm personality for HOST upgrade {remote['id']}"
            )
        return ids.pop()

    def _build_payload(self, spec, plan):
        return self.provider.build_upgrade_payload(
            plan["domainId"],
            plan["bundleId"],
            plan["targetVersion"],
            spec["type"],
            draft_mode=spec["submission"].draft_mode,
            schedule_for_later=spec.get("schedule_for_later"),
            scheduled_timestamp=spec.get("scheduled_timestamp"),
            **spec["options"],
        )

    def _refresh_submission(self, spec, plan):
        """Resolve the mode again after a possible SDDC Manager upgrade."""
        submission = spec["submission_policy"].resolve(self.provider, spec.get("draft_mode"))
        if submission == spec["submission"]:
            return
        if not submission.uses_draft and not spec["requires_timing"]:
            raise CommandExecutionError(
                f"{spec['name']}: direct submission requires schedule_for_later"
            )
        spec["submission"] = submission
        spec["payload"] = self._build_payload(spec, plan)

    def _assess(self, spec, plan, *, completed=False):
        decision = self.provider.assess_upgrade(
            spec["type"], plan["domainId"], spec["bundle"], spec["options"], completed=completed
        )
        self.log.info(
            "VCF %s domain=%s bundle=%s resource=%s applicability=%s source=%s",
            spec["type"],
            plan["domainId"],
            plan["bundleId"],
            plan["resourceId"],
            decision.status,
            decision.source,
        )
        return decision

    def _current_upgrade(self, spec, plan, remote, stage):
        if not remote or remote["status"] not in SUCCESS_UPGRADE:
            return remote
        decision = self._assess(spec, plan, completed=True)
        if decision.status == "COMPLETED":
            return remote
        if stage not in {"report", "execute"} and (
            decision.status == "AVAILABLE"
            or (decision.status == "DEFERRED" and spec["submission"].uses_draft)
        ):
            return None
        raise CommandExecutionError(
            f"{spec['name']}: completion unconfirmed for {plan['bundleId']} "
            f"({decision.status} from {decision.source})"
        )

    def _component(self, spec, plan, remote, life, stage, create_only):
        ctype, options = spec["type"], spec.get("options") or {}
        submission = spec["submission"]
        result = {
            "component": spec["name"],
            "targetVersion": plan["targetVersion"],
            "changed": False,
        }
        status = remote.get("status") if remote else None
        uid = remote["id"] if remote else None
        if remote:
            spec["submission_policy"].check_recovered(submission, uid, status, stage)
            self.provider.validate_recovered_options(remote, spec["payload"])
            result["upgradeId"] = uid
            if status in SUCCESS_UPGRADE:
                if ctype == "SDDC_MANAGER" or stage in {"all", "report"}:
                    result["health"] = self._health(plan, ctype, options)
                return dict(result, status="COMPLETED", skipped=True)
            if remote.get("_retryable_task_id"):
                if stage == "report":
                    raise CommandExecutionError(f"Upgrade {uid} has not completed successfully")
                if create_only:
                    return dict(result, status=status)
                # SDDC Manager starts a task retry at once. It cannot schedule the retry.
                if stage != "precheck" and spec.get("schedule_for_later"):
                    raise CommandExecutionError(
                        f"Upgrade {uid} can only be retried now; set schedule_for_later=false"
                    )
                result["changed"] |= self._precheck(uid, plan, ctype, life)
                if stage == "precheck":
                    return dict(result, status="PRECHECK_COMPLETED")
                task_id = remote["_retryable_task_id"]
                try:
                    self.provider.retry_upgrade(task_id)
                except (SddcConnectionError, SddcHttpError) as exc:
                    if isinstance(exc, SddcHttpError) and exc.status_code not in TRANSIENT_HTTP:
                        raise
                    current = self.provider.upgrade_status(uid)
                    if current.get("status") not in ACTIVE_UPGRADE | SUCCESS_UPGRADE:
                        raise CommandExecutionError(
                            f"Retry outcome unknown for upgrade {uid}; inspect its task before retrying"
                        ) from exc
                result["changed"] = True
                if stage == "execute":
                    return dict(result, status="SUBMITTED")
                status = "IN_PROGRESS"
            if status not in ACTIVE_UPGRADE | DRAFT_UPGRADE_STATUSES:
                raise CommandExecutionError(f"Upgrade {uid} requires reconciliation: {status}")
        if stage == "execute":
            if status in ACTIVE_UPGRADE:
                return dict(result, status=status)
            if status != "DRAFT" or not submission.uses_draft:
                raise CommandExecutionError(
                    f"{ctype} upgrade cannot execute as a draft from {status or 'UNKNOWN'}"
                )
            self._precheck(uid, plan, ctype, life)
            executed = self.provider.execute_upgrade(
                uid, spec["schedule_for_later"], spec.get("scheduled_timestamp")
            )
            return dict(result, status="SUBMITTED", changed=executed["changed"])
        if stage == "report":
            raise CommandExecutionError(
                f"{spec['name']}: not upgraded yet; no completed matching upgrade"
            )
        if not remote:
            downloaded = self.bundle_downloaded(
                ctype,
                spec["target_version"],
                True,
                life["bundle_timeout_seconds"],
                life["poll_interval_seconds"],
                image_type="PATCH",
                bundle=spec["bundle"],
            )
            result["changed"] = downloaded["changed"]
            spec["bundle"] = dict(spec["bundle"], downloadStatus="SUCCESSFUL")
            decision = self._assess(spec, plan)
            if decision.status == "COMPLETED":
                return dict(result, status="COMPLETED", skipped=True, source=decision.source)
            decision.check(ctype, plan["domainId"], plan["bundleId"])
            if not submission.uses_draft:
                result["changed"] |= self._precheck(None, plan, ctype, life)
                if stage == "precheck":
                    return dict(result, status="PRECHECK_COMPLETED")
            recovered = self.provider.find_upgrade(
                plan["domainId"], plan["bundleId"], ctype, options
            )
            recovered = self._current_upgrade(spec, plan, recovered, stage)
            if recovered:
                return self._component(spec, plan, recovered, life, stage, create_only)
            try:
                created = self.provider.create_upgrade(
                    domain_id=plan["domainId"],
                    bundle_id=plan["bundleId"],
                    target_version=plan["targetVersion"],
                    component_type=ctype,
                    draft_mode=submission.draft_mode,
                    schedule_for_later=spec.get("schedule_for_later"),
                    scheduled_timestamp=spec.get("scheduled_timestamp"),
                    **options,
                )
            except (SddcConnectionError, SddcHttpError) as exc:
                if isinstance(exc, SddcHttpError) and exc.status_code not in TRANSIENT_HTTP:
                    raise
                recovered = self.provider.find_upgrade(
                    plan["domainId"], plan["bundleId"], ctype, options
                )
                if not recovered:
                    raise CommandExecutionError(
                        "Creation outcome unknown; inspect SDDC Manager tasks before retrying"
                    ) from exc
                recovered = self._current_upgrade(spec, plan, recovered, stage)
                if not recovered:
                    raise CommandExecutionError(
                        "Creation outcome unknown; completion unconfirmed"
                    ) from exc
                return self._component(spec, plan, recovered, life, stage, create_only)
            if created.get("skipped"):
                return dict(result, status="COMPLETED", skipped=True, source=created["source"])
            uid = created["upgradeId"]
            result.update(changed=True, upgradeId=uid, draftModeUsed=created["draftModeUsed"])
            status = "PENDING" if created["draftModeUsed"] else "IN_PROGRESS"
        if create_only:
            return result
        if submission.uses_draft and status in DRAFT_UPGRADE_STATUSES:
            self.provider.wait_draft(
                uid, life["precheck_timeout_seconds"], life["poll_interval_seconds"]
            )
            result["changed"] |= self._precheck(uid, plan, ctype, life)
            if stage == "precheck":
                return dict(result, status="PRECHECK_COMPLETED")
            executed = self.provider.execute_upgrade(
                uid,
                spec.get("schedule_for_later"),
                spec.get("scheduled_timestamp"),
            )
            result["changed"] |= executed["changed"]
        if stage == "precheck":
            return dict(result, status=status)
        monitored = self.provider.wait_upgrade(
            uid, life["upgrade_timeout_seconds"], life["poll_interval_seconds"]
        )
        self._current_upgrade(spec, plan, {"status": monitored["upgradeStatus"]}, "report")
        result["upgradeStatus"] = monitored["upgradeStatus"]
        result["status"] = "UPGRADE_COMPLETED" if stage == "upgrade" else "COMPLETED"
        if stage == "all" or ctype == "SDDC_MANAGER":
            result["health"] = self._health(plan, ctype, options)
        return result

    def _expand(self, components):
        if not isinstance(components, (list, tuple)) or not components:
            raise CommandExecutionError("An explicit nonempty sequence is required")
        expanded = []
        for raw in components:
            spec = {"type": raw} if isinstance(raw, str) else dict(raw)
            if not boolean(spec.get("enabled", True), "enabled"):
                continue
            spec["type"] = _component(spec.get("type"))
            if (
                spec.get("force")
                or spec.get("allow_upgrade_on_precheck_failure")
                or spec.get("fail_on_precheck_error", True) is not True
            ):
                raise CommandExecutionError("Force and precheck bypasses are not supported")
            clusters = spec.pop("clusters", None)
            if clusters is not None:
                if spec["type"] != "HOST" or not clusters:
                    raise CommandExecutionError("clusters must be a nonempty HOST cluster list")
                for cluster in clusters:
                    item = dict(spec)
                    item["name"] = "HOST:" + str(
                        cluster.get("cluster_id") or cluster.get("cluster_name", "")
                    )
                    item["options"] = layer_options(
                        spec.get("options"), {k: v for k, v in cluster.items() if k != "name"}
                    )
                    expanded.append(item)
            else:
                spec.setdefault("name", spec["type"])
                expanded.append(spec)
        keys = set()
        for spec in expanded:
            if spec["name"] in keys:
                raise CommandExecutionError("Sequence component names must be unique")
            keys.add(spec["name"])
            target = spec.get("target_version")
            spec["target_version"] = validate_target_version(target)
            draft = spec.get("draft_mode")
            if draft is not None:
                spec["draft_mode"] = draft = boolean(draft)
            policy = _COMPONENT_SUBMISSION.get(spec["type"], _DRAFT_SUBMISSION)
            policy.validate(draft)
            spec["submission_policy"] = policy
            options = dict(spec.get("options") or {})
            spec["options"] = options
            reserved = {
                "domain_id",
                "bundle_id",
                "target_version",
                "component_type",
                "draft_mode",
                "schedule_for_later",
                "scheduled_timestamp",
                "self",
            }
            valid = (
                set(inspect.signature(VcfUpgradeProvider.build_upgrade_payload).parameters)
                - reserved
            )
            if spec["type"] in {"HOST", "NSX_EDGE"}:
                valid.add("cluster_name")
            if spec["type"] == "HOST":
                valid.add("personality_name")
                if "personality_id" in options or "personality_name" in options:
                    spec.pop("host_image", None)
                if (
                    options.get("cluster_id") is None
                    and "cluster_name" in options
                    and (
                        not isinstance(options["cluster_name"], str)
                        or not options["cluster_name"].strip()
                    )
                ):
                    raise CommandExecutionError("A nonempty cluster_name is required")
                if (
                    options.get("personality_id") is None
                    and "personality_name" in options
                    and (
                        not isinstance(options["personality_name"], str)
                        or not options["personality_name"].strip()
                    )
                ):
                    raise CommandExecutionError("A nonempty personality_name is required")
            if set(options) - valid:
                raise CommandExecutionError(
                    f"Unsupported upgrade options: {sorted(set(options) - valid)}"
                )
            if "host_image" in spec:
                if spec["type"] != "HOST" or not (
                    options.get("cluster_id") or options.get("cluster_name")
                ):
                    raise CommandExecutionError("Host image import requires HOST and cluster_id")
            elif spec["type"] == "HOST" and not all(
                (
                    options.get("cluster_id") or options.get("cluster_name"),
                    options.get("personality_id") or options.get("personality_name"),
                )
            ):
                raise CommandExecutionError("HOST requires cluster_id and personality_id")
        # Stable sort: components run in COMPONENT_ORDER; entries of the same type
        # (e.g. several HOST clusters) keep the order they were given in.
        expanded.sort(key=lambda spec: COMPONENT_ORDER.index(spec["type"]))
        return expanded

    def sequence(
        self,
        components,
        *,
        domain_id=None,
        lifecycle=None,
        dry_run=False,
        create_only=False,
        sync_depot=False,
        stage="all",
        prepare_host_image=None,
        expected_upgrade_id=None,
        domain_name=None,
    ):
        read_only = (
            boolean(dry_run)
            or stage == "report"
            or (stage == "validate" and not boolean(sync_depot))
        )
        with self.manager_lock(read_only=read_only):
            return self._sequence(
                components,
                domain_id=domain_id,
                lifecycle=lifecycle,
                dry_run=dry_run,
                create_only=create_only,
                sync_depot=sync_depot,
                stage=stage,
                prepare_host_image=prepare_host_image,
                expected_upgrade_id=expected_upgrade_id,
                domain_name=domain_name,
            )

    def _sequence(
        self,
        components,
        *,
        domain_id=None,
        lifecycle=None,
        dry_run=False,
        create_only=False,
        sync_depot=False,
        stage="all",
        prepare_host_image=None,
        expected_upgrade_id=None,
        domain_name=None,
    ):
        if stage == "execute":
            _id(expected_upgrade_id, "upgrade_id")
        if stage not in STAGES:
            raise CommandExecutionError(f"Unsupported stage {stage!r}; use one of {STAGES}")
        dry_run = boolean(dry_run)
        validating = dry_run or stage == "validate"
        life = {
            "depot_sync_timeout_seconds": 3600,
            "bundle_timeout_seconds": 14400,
            "precheck_timeout_seconds": 7200,
            "upgrade_timeout_seconds": 43200,
            "poll_interval_seconds": 60,
        }
        life.update(lifecycle or {})
        for key in (
            "bundle_timeout_seconds",
            "precheck_timeout_seconds",
            "upgrade_timeout_seconds",
        ):
            poll_settings(life[key], life["poll_interval_seconds"])
        # Validate the complete sequence before submitting any component.
        expanded = self._expand(components)
        if not expanded:
            return self.result(False, "All sequence components are disabled", sequence=[])
        domain = self.provider.resolve_domain_id(domain_id, domain_name)
        if stage == "image" and (
            prepare_host_image is None or any("host_image" not in spec for spec in expanded)
        ):
            raise CommandExecutionError("The image stage requires host image configuration")
        if stage == "execute" and len(expanded) != 1:
            raise CommandExecutionError("Executing a draft requires one component")
        manager_precedes = False
        for spec in expanded:
            spec["after_manager"] = manager_precedes and stage in {"all", "validate", "upgrade"}
            manager_precedes |= spec["type"] == "SDDC_MANAGER" and not create_only
            if spec["after_manager"]:
                spec["schedule_for_later"] = validate_schedule(
                    spec.get("schedule_for_later"),
                    spec.get("scheduled_timestamp"),
                    required=spec.get("require_execution_approval") or stage in {"all", "upgrade"},
                )
                continue
            submission = spec["submission_policy"].resolve(self.provider, spec.get("draft_mode"))
            spec["submission"] = submission
            spec["requires_timing"] = spec.get("require_execution_approval") or (
                stage in {"all", "upgrade", "execute"}
                and (not create_only or not submission.uses_draft)
            )
            spec["schedule_for_later"] = validate_schedule(
                spec.get("schedule_for_later"),
                spec.get("scheduled_timestamp"),
                required=spec["requires_timing"],
            )
        results = []
        scoped = []
        for spec in expanded:
            ctype = spec["type"]
            options = spec["options"]
            if ctype == "NSX_EDGE":
                cluster_id = options.pop("cluster_id", None)
                cluster_name = options.pop("cluster_name", None)
                if cluster_id is not None or cluster_name is not None:
                    edge = self.provider.resolve_edge_cluster(
                        domain, cluster_id=cluster_id, cluster_name=cluster_name
                    )
                    options["cluster_id"] = edge["id"]
            if ctype == "HOST" and "cluster_name" in options:
                name = options.pop("cluster_name")
                if options.get("cluster_id") is None:
                    options["cluster_id"] = self.provider.resolve_cluster_id(domain, name)
            if ctype == "HOST" and "personality_name" in options:
                name = options.pop("personality_name")
                if options.get("personality_id") is None:
                    personality_id = self.provider.find_personality(name)
                    if personality_id is None:
                        raise CommandExecutionError(f"No personality named {name!r} found")
                    options["personality_id"] = personality_id
            cluster = options.get("cluster_id")
            try:
                spec["resource_id"] = self.provider.resolve_upgrade_resource(domain, ctype, cluster)
            except CommandExecutionError:
                if not boolean(spec.get("skip_inapplicable", False)):
                    raise
                reason = self.provider.component_absence_reason(ctype, domain, cluster)
                if not reason:
                    raise
                results.append({"component": spec["name"], "reason": reason, "skipped": True})
                continue
            scoped.append(spec)
        deferred = [spec for spec in scoped if spec["after_manager"]]
        scoped = [spec for spec in scoped if not spec["after_manager"]]
        if scoped and boolean(sync_depot) and not dry_run and stage not in {"report", "execute"}:
            self._sync_depot(life["depot_sync_timeout_seconds"], life["poll_interval_seconds"])
        for spec in scoped:
            if spec["target_version"] == "latest":
                spec["active_bundle"] = self.provider.active_bundle(
                    domain, spec["type"], spec["options"]
                )
                if spec["requires_timing"] and spec["active_bundle"] is None:
                    validate_schedule(
                        spec["schedule_for_later"], spec.get("scheduled_timestamp"), future=True
                    )
        pending = []
        for spec in scoped:
            ctype = spec["type"]
            target = spec["target_version"]
            bundle = spec.get("active_bundle")
            if bundle is None:
                bundle = self.provider.find_bundle(ctype, target, image_type="PATCH")
            skip = boolean(spec.get("skip_inapplicable", False))
            if not bundle:
                if skip:
                    reason = self.provider.component_absence_reason(
                        ctype, domain, spec["options"].get("cluster_id")
                    )
                    if reason:
                        results.append(
                            {"component": spec["name"], "reason": reason, "skipped": True}
                        )
                        continue
                raise CommandExecutionError(
                    f"{spec['name']}: no matching PATCH bundle in the depot for target {target}"
                )
            spec["bundle"] = bundle
            plan = {
                "domainId": domain,
                "bundleId": bundle["id"],
                "targetVersion": bundle_target_version(bundle),
                "resourceId": spec["resource_id"],
                "sddcManager": urlsplit(self.provider.client.base_url).hostname,
            }
            options = dict(spec.get("options") or {})
            if "host_image" in spec:
                identity = [
                    domain,
                    options["cluster_id"],
                    bundle["id"],
                    spec["host_image"].get("esx_version"),
                ]
                name = "esx-" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:24]
                personality = self.provider.find_personality(name)
                if personality:
                    options["personality_id"] = personality
            spec["options"] = options
            remote = self.provider.find_upgrade(domain, bundle["id"], ctype, options)
            remote = self._current_upgrade(spec, plan, remote, stage)
            if stage == "execute" and (not remote or remote.get("id") != expected_upgrade_id):
                raise CommandExecutionError(
                    "upgrade_id does not match the selected component, build and scope"
                )
            if (
                stage == "execute"
                and not remote.get("_retryable_task_id")
                and remote["status"] not in EXECUTE_STAGE_STATUSES
            ):
                raise CommandExecutionError(f"Upgrade cannot execute from {remote['status']}")
            if spec["requires_timing"] and (
                not remote or remote["status"] not in ACTIVE_UPGRADE | SUCCESS_UPGRADE
            ):
                validate_schedule(
                    spec["schedule_for_later"],
                    spec.get("scheduled_timestamp"),
                    future=True,
                )
            if skip and not remote:
                reason = self.provider.component_absence_reason(
                    ctype, domain, options.get("cluster_id")
                )
                if reason:
                    results.append({"component": spec["name"], "reason": reason, "skipped": True})
                    continue
            if (
                remote
                and remote["status"] in SUCCESS_UPGRADE
                and "host_image" in spec
                and not personality
            ):
                remote = None
            if not remote:
                decision = self._assess(spec, plan)
                if decision.status == "COMPLETED":
                    result = {
                        "component": spec["name"],
                        **plan,
                        "status": "COMPLETED",
                        "reason": f"confirmed complete by {decision.source}",
                        "skipped": True,
                    }
                    if stage in {"report", "all"}:
                        result["health"] = self._health(plan, ctype, options)
                    results.append(result)
                    continue
                spec["assessment"] = decision
                if decision.status != "PENDING" or not pending:
                    decision.check(ctype, domain, bundle["id"])
            if "host_image" in spec:
                personality = self._host_personality(remote, personality)
                if stage == "image":
                    if personality:
                        results.append(
                            {
                                "component": spec["name"],
                                "personalityId": personality,
                                "changed": False,
                            }
                        )
                    else:
                        action = prepare_host_image(spec, bundle, name)
                        spec["image_name"] = name
                        pending.append((spec, plan, remote, action))
                    continue
                if not personality and not validating and not remote:
                    raise CommandExecutionError(
                        f"{spec['name']}: run the host image import step first"
                    )
                options["personality_id"] = personality or "pending-image-import"
            spec["options"] = options
            spec["payload"] = self._build_payload(spec, plan)
            pending.append((spec, plan, remote, None))
        for index, (spec, plan, remote, action) in enumerate(pending):
            if not validating and not action:
                self._refresh_submission(spec, plan)
            if (index or action) and not validating:
                remote = self.provider.find_upgrade(
                    plan["domainId"],
                    plan["bundleId"],
                    spec["type"],
                    spec.get("options") or {},
                )
                remote = self._current_upgrade(spec, plan, remote, stage)
                if not remote:
                    decision = self._assess(spec, plan)
                    decision.check(spec["type"], domain, plan["bundleId"])
                    if decision.status == "COMPLETED":
                        results.append(
                            {
                                "component": spec["name"],
                                **plan,
                                "status": "COMPLETED",
                                "skipped": True,
                            }
                        )
                        continue
            if validating:
                complete = remote and remote.get("status") in SUCCESS_UPGRADE
                if remote and "payload" in spec:
                    self.provider.validate_recovered_options(remote, spec["payload"])
                if complete:
                    self._health(plan, spec["type"], spec.get("options") or {})
                decision = spec.get("assessment")
                results.append(
                    {
                        "component": spec["name"],
                        **plan,
                        "upgradeId": remote.get("id") if remote else None,
                        "status": remote.get("status") if remote else decision.status,
                        **({"source": decision.source} if decision else {}),
                        "changed": bool(dry_run and not complete),
                        "dryRun": True,
                    }
                )
            elif action:
                personality = self._host_personality(
                    remote, self.provider.find_personality(spec["image_name"])
                )
                results.append(
                    {
                        "component": spec["name"],
                        "personalityId": personality or _id(action(), "personality_id"),
                        "changed": not personality,
                    }
                )
            else:
                result = self._component(spec, plan, remote, life, stage, create_only)
                results.append({**plan, **result})
        if deferred and validating:
            for spec in deferred:
                bundle = self.provider.find_bundle(
                    spec["type"], spec["target_version"], image_type="PATCH"
                )
                results.append(
                    {
                        "component": spec["name"],
                        "domainId": domain,
                        "targetVersion": (
                            bundle_target_version(bundle) if bundle else spec["target_version"]
                        ),
                        "status": "DEFERRED",
                        "source": "waiting for the SDDC Manager upgrade",
                        "changed": bool(dry_run),
                        "dryRun": True,
                    }
                )
        elif deferred:
            tail = self._sequence(
                deferred,
                domain_id=domain,
                lifecycle=life,
                sync_depot=sync_depot,
                stage=stage,
                prepare_host_image=prepare_host_image,
            )
            results.extend(tail["data"]["sequence"])
        comment = f"VCF upgrade stage {stage}"
        if any(r.get("status") == "DEFERRED" for r in results):
            comment += " (applicability deferred to server validation)"
        if all(r.get("reason") for r in results):
            comment = "VCF upgrade skipped for " + ", ".join(
                f"{r['component']} ({r['reason']})" for r in results
            )
        return self.result(any(r.get("changed") for r in results), comment, sequence=results)

    def full_upgrade(
        self,
        component_type,
        target_version,
        domain_id=None,
        bundle_timeout=14400,
        upgrade_timeout=43200,
        interval=60,
        schedule_for_later=None,
        scheduled_timestamp=None,
        draft_mode=None,
        dry_run=False,
        *,
        domain_name=None,
        **options,
    ):
        """Use the same resumable workflow for a single component."""
        spec = {
            "type": component_type,
            "target_version": target_version,
            "draft_mode": draft_mode,
            "schedule_for_later": schedule_for_later,
            "scheduled_timestamp": scheduled_timestamp,
            "options": options,
        }
        return self.sequence(
            [spec],
            domain_id=domain_id,
            lifecycle={
                "bundle_timeout_seconds": bundle_timeout,
                "upgrade_timeout_seconds": upgrade_timeout,
                "poll_interval_seconds": interval,
            },
            dry_run=dry_run,
            domain_name=domain_name,
        )
