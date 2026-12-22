"""Serial, checkpointed VCF upgrade orchestration.

An intent is persisted before each non-idempotent submission. If the process
loses the submission result, recovery stops for reconciliation rather than
risking a duplicate upgrade. Only a confirmed remote ID permits automatic resume.
"""

import hashlib
import inspect
import json
import logging
import os
import re
import tempfile
import time
from contextlib import ExitStack
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from pathlib import Path
from uuid import uuid4

from saltext.vcf.clients.vcf_upgrade import FAIL_UPGRADE
from saltext.vcf.clients.vcf_upgrade import SUCCESS_UPGRADE

try:
    import fcntl
except ImportError:  # Windows has no fcntl; msvcrt provides the file lock.
    fcntl = None
try:
    import msvcrt
except ImportError:  # POSIX has no msvcrt.
    msvcrt = None

from saltext.vcf.clients.vcf_upgrade import VcfUpgradeProvider
from saltext.vcf.clients.vcf_upgrade import _component
from saltext.vcf.clients.vcf_upgrade import _id
from saltext.vcf.clients.vcf_upgrade import _version
from saltext.vcf.utils.vcf_upgrade_transport import CommandExecutionError
from saltext.vcf.utils.vcf_upgrade_transport import SddcConnectionError
from saltext.vcf.utils.vcf_upgrade_transport import SddcHttpError
from saltext.vcf.utils.vcf_upgrade_transport import boolean
from saltext.vcf.utils.vcf_upgrade_transport import poll_settings

# Fixed execution order for a multi-component sequence, whatever order the caller lists.
COMPONENT_ORDER = ("SDDC_MANAGER", "HCX", "NSX_T_MANAGER", "VCENTER", "HOST", "NSX_EDGE")

# The host SLS imports its image first. Each component then validates, prechecks, upgrades
# and reports. "all" runs the upgrade workflow using the configured or checkpointed image.
STAGES = ("all", "image", "validate", "precheck", "upgrade", "report")
# Phases at or after a passed precheck.
PRECHECKED = {
    "PRECHECK_COMPLETED",
    "EXECUTE_SUBMITTING",
    "EXECUTING",
    "UPGRADE_COMPLETED",
    "COMPLETED",
}
PRECHECK_TERMINAL = SUCCESS_UPGRADE | FAIL_UPGRADE | {"COMPLETED", "TIMED_OUT"}

# SDDC Manager services can restart right after an upgrade; retry read-only validation.
HEALTH_RETRY_ATTEMPTS = 5
HEALTH_RETRY_DELAY_SECONDS = 60
TRANSIENT_HTTP = {408, 429, 500, 502, 503, 504}


def checkpoint_part(value):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(value)).strip("._") or "unknown"


class VcfUpgradeOrchestrator:
    def __init__(
        self,
        provider,
        logger=None,
        checkpoint_file="/var/cache/salt/minion/vcf-upgrade.json",
        *,
        checkpoint_prefix=None,
    ):
        self.provider = provider
        self.log = logger or logging.getLogger(__name__)
        self.checkpoint_file = None if checkpoint_prefix else str(checkpoint_file)
        self._checkpoint_prefix = checkpoint_prefix

    @staticmethod
    def result(_changed, comment, **data):
        data.pop("changed", None)
        return {"changed": bool(_changed), "comment": comment, "data": data}

    def _load(self, checkpoint_file=None):
        path = checkpoint_file or self.checkpoint_file
        if path is None:
            return {"components": {}}
        try:
            with open(path, encoding="utf-8") as stream:
                state = json.load(stream)
        except FileNotFoundError:
            return {"components": {}}
        except (ValueError, OSError) as exc:
            raise CommandExecutionError(
                "Cannot read checkpoint; reconcile it before retrying"
            ) from exc
        if (
            not isinstance(state, dict)
            or not isinstance(state.get("components"), dict)
            or not isinstance(state.get("targets", {}), dict)
        ):
            raise CommandExecutionError("Invalid checkpoint; reconcile it before retrying")
        return state

    def _target_checkpoint(self, targets):
        builds = "+".join(
            sorted({checkpoint_part(target) for target in targets.values() if target})
        )
        return f"{self._checkpoint_prefix}{builds}.json"

    def _existing_auto_checkpoint(self):
        """Find the existing automatically selected target for this checkpoint prefix."""
        prefix = Path(self._checkpoint_prefix)
        matches = []
        for path in prefix.parent.glob(f"{prefix.name}[0-9]*.json"):
            state = self._load(path)
            targets = state.get("targets")
            if state["components"] and targets and path == Path(self._target_checkpoint(targets)):
                matches.append(str(path))
        if len(matches) > 1:
            raise CommandExecutionError(
                "Multiple automatic checkpoints match; specify checkpoint_file"
            )
        return next(iter(matches), None)

    @staticmethod
    def _lock_file(stream):
        """Take a non-blocking exclusive lock; raise ``BlockingIOError`` if it is held."""
        if fcntl:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise BlockingIOError from exc

    @staticmethod
    def _unlock_file(stream):
        if fcntl:
            fcntl.flock(stream, fcntl.LOCK_UN)
        else:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)

    @contextmanager
    def _lock(self, checkpoint_file=None):
        path = Path(checkpoint_file or self.checkpoint_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path) + ".lock", os.O_CREAT | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as stream:
            try:
                self._lock_file(stream)
            except BlockingIOError:
                raise CommandExecutionError("Another upgrade uses this checkpoint") from None
            try:
                yield
            finally:
                self._unlock_file(stream)

    def _save(self, state):
        directory = str(Path(self.checkpoint_file).parent)
        fd, temporary = tempfile.mkstemp(prefix=".vcf-upgrade-", dir=directory, text=True)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(state, stream, indent=2, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.checkpoint_file)
            if os.name != "nt":
                # Directories cannot be opened (or fsynced) on Windows.
                directory_fd = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def _mark(self, state, key, phase, **data):
        checkpoint = state.setdefault("components", {}).setdefault(key, {})
        checkpoint.update(data)
        checkpoint["phase"] = phase
        checkpoint["updatedAt"] = datetime.now(timezone.utc).isoformat()
        self._save(state)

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
    ):
        component_type = _component(component_type)
        if not target_version:
            raise CommandExecutionError("An explicit target version/build is required")
        poll_settings(timeout, interval)
        dry_run, wait = boolean(dry_run), boolean(wait)
        if boolean(sync_depot) and not dry_run:
            self._sync_depot(3600, interval)
        existing = self.provider.find_bundle(component_type, target_version, "SUCCESSFUL")
        if existing:
            return self.result(
                False,
                "VCF upgrade bundle already downloaded",
                bundleId=existing["id"],
                version=existing.get("version"),
                downloadStatus="SUCCESSFUL",
            )
        if dry_run:
            bundle = self.provider.find_bundle(component_type, target_version)
            if not bundle:
                raise CommandExecutionError("No matching bundle found")
            return self.result(
                True, "VCF upgrade bundle would be downloaded", bundleId=bundle["id"]
            )
        data = self.provider.ensure_bundle_download(component_type, target_version)
        changed = data.get("changed", False)
        if wait and data.get("downloadStatus") != "SUCCESSFUL":
            data.update(self.provider.wait_bundle(data["bundleId"], timeout, interval))
        return self.result(
            changed, "VCF upgrade bundle ready" if wait else "Bundle download submitted", **data
        )

    def upgrade_created(self, **kwargs):
        dry = boolean(kwargs.pop("dry_run", False))
        # Raw creation is imperative; checkpointed states call sequence/full_upgrade.
        if dry:
            return self.result(True, "VCF upgrade would be created", **kwargs)
        return self.result(True, "VCF upgrade created", **self.provider.create_upgrade(**kwargs))

    def upgrade_executed(
        self, upgrade_id, schedule_for_later=False, scheduled_timestamp=None, dry_run=False
    ):
        status = str(self.provider.upgrade_status(upgrade_id).get("status", "")).upper()
        if status in {
            "SCHEDULED",
            "IN_PROGRESS",
            "COMPLETED_WITH_SUCCESS",
            "SUCCESSFUL",
            "SUCCESS",
        }:
            return self.result(False, f"VCF upgrade already {status}", upgradeId=upgrade_id)
        if status != "DRAFT":
            raise CommandExecutionError(f"Upgrade cannot execute from {status or 'UNKNOWN'}")
        if boolean(dry_run):
            return self.result(True, "VCF upgrade would be executed", upgradeId=upgrade_id)
        data = self.provider.execute_upgrade(upgrade_id, schedule_for_later, scheduled_timestamp)
        return self.result(
            data.get("changed", True), "VCF upgrade execution submitted", upgradeId=upgrade_id
        )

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

    def _precheck_before_create(self, state, key, plan, ctype, lifecycle):
        """Run and enforce a precheck ahead of an upgrade that starts on creation."""
        cp = state.get("components", {}).get(key, {})
        if cp.get("phase") == "PRECHECK_COMPLETED":
            return False
        started = False
        if not cp.get("checkSetId"):
            self._mark(state, key, "PRECHECK_SUBMITTING", **plan)
            precheck = self.provider.start_precheck(None, plan["domainId"], plan["bundleId"], ctype)
            self._mark(state, key, "PRECHECK_RUNNING", checkSetId=precheck["checkSetId"])
            started = True
        check_set_id = state["components"][key]["checkSetId"]
        result = self.provider.wait_precheck(
            check_set_id,
            lifecycle["precheck_timeout_seconds"],
            lifecycle["poll_interval_seconds"],
            False,
        )
        if result.get("failed"):
            # Drop the finished check set so a rerun after remediation starts a fresh one.
            self._mark(state, key, "PRECHECK_FAILED", checkSetId=None)
            names = [
                i["validationName"] for i in result.get("issues") or [] if i.get("validationName")
            ]
            detail = f": {', '.join(names)}" if names else "; inspect get_precheck_status"
            raise CommandExecutionError(f"Precheck failed for {key} ({check_set_id}){detail}")
        self._mark(state, key, "PRECHECK_COMPLETED")
        return started

    def _precheck_draft(self, state, key, plan, ctype, lifecycle):
        checkpoint = state["components"][key]
        check_set_id = checkpoint.get("checkSetId")
        wait_args = (lifecycle["precheck_timeout_seconds"], lifecycle["poll_interval_seconds"])
        result = None
        if check_set_id:
            result = self.provider.wait_precheck(check_set_id, *wait_args, False)
            if (
                checkpoint["phase"] == "PRECHECK_RUNNING"
                and result.get("failed")
                and result.get("status") in PRECHECK_TERMINAL
            ):
                # Older checkpoints kept the failed run ID. Retry on the same draft.
                result = None

        started = result is None
        if result is None:
            self._mark(state, key, "PRECHECK_SUBMITTING", checkSetId=None)
            precheck = self.provider.start_precheck(
                checkpoint["upgradeId"], plan["domainId"], plan["bundleId"], ctype
            )
            check_set_id = precheck["checkSetId"]
            self._mark(state, key, "PRECHECK_RUNNING", checkSetId=check_set_id)
            result = self.provider.wait_precheck(check_set_id, *wait_args, False)

        if result.get("failed"):
            # Partial failures can arrive while the check set is still running.
            if result.get("status") in PRECHECK_TERMINAL:
                self._mark(state, key, "PRECHECK_FAILED", checkSetId=None)
            names = dict.fromkeys(
                issue["validationName"]
                for issue in result.get("issues") or []
                if issue.get("validationName")
            )
            detail = f": {', '.join(names)}" if names else "; inspect get_precheck_status"
            raise CommandExecutionError(f"VCF precheck {check_set_id} failed{detail}")
        self._mark(state, key, "PRECHECK_COMPLETED")
        return started

    def _reported(self, spec, state):
        """Verify a finished upgrade against the inventory (the ``report`` step)."""
        ctype, key = spec["type"], spec["name"]
        cp = state.get("components", {}).get(key, {})
        if cp.get("phase") not in ("UPGRADE_COMPLETED", "COMPLETED"):
            raise CommandExecutionError(
                f"{key}: not upgraded yet (phase {cp.get('phase')}); run the upgrade step first"
            )
        plan = {k: cp[k] for k in ("domainId", "bundleId", "targetVersion")}
        health = self._health(plan, ctype, spec.get("options") or {})
        changed = cp["phase"] != "COMPLETED"
        if changed:
            self._mark(state, key, "COMPLETED", health=health)
        return {
            "component": key,
            "targetVersion": plan["targetVersion"],
            "status": "COMPLETED",
            "health": health,
            "changed": changed,
        }

    def _host_image(self, spec, bundle, state, prepare_host_image, dry_run=False):
        key = spec["name"]
        cp = state["components"].get(key, {})
        if cp.get("personalityId"):
            return {
                "component": key,
                "personalityId": cp["personalityId"],
                "skipped": True,
                "changed": False,
            }
        if cp.get("phase"):
            raise CommandExecutionError(
                f"{key}: image submission outcome is unknown; reconcile image "
                f"{cp.get('imageName')} before retrying"
            )
        image_name = "esx-" + uuid4().hex[:16]
        import_image = prepare_host_image(spec, bundle, image_name)
        if dry_run:
            return {"component": key, "dryRun": True, "changed": True}
        self._mark(
            state, key, "IMAGE_SUBMITTING", imageName=image_name, targetVersion=bundle["version"]
        )
        personality_id = _id(import_image(), "personality_id")
        self._mark(state, key, "IMAGE_IMPORTED", personalityId=personality_id)
        return {
            "component": key,
            "imageName": image_name,
            "personalityId": personality_id,
            "changed": True,
        }

    def _component(self, spec, target, domain_id, lifecycle, state, create_only=False, stage="all"):
        ctype, key = spec["type"], spec["name"]
        cp = state.get("components", {}).get(key, {})
        options = spec.get("options") or {}
        phase = cp.get("phase")
        if stage == "report":
            return self._reported(spec, state)
        if "host_image" in spec:
            if not cp.get("personalityId"):
                raise CommandExecutionError(f"{key}: run the host image import step first")
            options = dict(options, personality_id=cp["personalityId"])
        if stage == "precheck" and phase in PRECHECKED:
            return {"component": key, "skipped": True, "phase": phase, "changed": False}
        if phase in ("CREATING", "PRECHECK_SUBMITTING"):
            raise CommandExecutionError(
                f"{key}: submission outcome is unknown; reconcile remote IDs in checkpoint before retrying"
            )
        if cp.get("upgradeId"):
            plan = {k: cp[k] for k in ("domainId", "bundleId", "targetVersion")}
            uid = cp["upgradeId"]
            if phase == "COMPLETED":
                self._health(plan, ctype, options)
                return {"component": key, "skipped": True, "upgradeId": uid, "changed": False}
            changed = False
        else:
            bundle = self.bundle_downloaded(
                ctype,
                target,
                True,
                lifecycle["bundle_timeout_seconds"],
                lifecycle["poll_interval_seconds"],
            )
            changed = bundle["changed"]
            plan = self.provider.plan(ctype, target, spec.get("domain_id") or domain_id)
            if ctype == "SDDC_MANAGER":
                # Cannot be drafted: creation starts the upgrade, so gate it on a precheck.
                changed = (
                    self._precheck_before_create(state, key, plan, ctype, lifecycle) or changed
                )
            if stage == "precheck" and ctype == "SDDC_MANAGER":
                # Creation starts the upgrade, so the precheck step ends here.
                return {
                    "component": key,
                    "targetVersion": plan["targetVersion"],
                    "status": "PRECHECK_COMPLETED",
                    "changed": changed,
                }
            self._mark(state, key, "CREATING", **plan)
            created = self.provider.create_upgrade(
                domain_id=plan["domainId"],
                bundle_id=plan["bundleId"],
                target_version=plan["targetVersion"],
                component_type=ctype,
                draft_mode=spec.get("draft_mode"),
                schedule_for_later=spec.get("schedule_for_later", False),
                scheduled_timestamp=spec.get("scheduled_timestamp"),
                **options,
            )
            uid = created["upgradeId"]
            changed = True
            self._mark(state, key, "CREATED", upgradeId=uid, draftModeUsed=created["draftModeUsed"])
            cp = state["components"][key]
        phase = cp["phase"]
        if create_only:
            return {
                "component": key,
                "upgradeId": uid,
                "changed": changed,
                "draftModeUsed": cp.get("draftModeUsed"),
                "targetVersion": plan["targetVersion"],
            }
        if cp.get("draftModeUsed") and phase not in {
            "EXECUTING",
            "EXECUTE_SUBMITTING",
            "UPGRADE_COMPLETED",
        }:
            # Creation returns before a DRAFT is necessarily visible.
            self.provider.wait_draft(
                uid, lifecycle["precheck_timeout_seconds"], lifecycle["poll_interval_seconds"]
            )
            changed = self._precheck_draft(state, key, plan, ctype, lifecycle) or changed
            if stage == "precheck":
                return {
                    "component": key,
                    "upgradeId": uid,
                    "targetVersion": plan["targetVersion"],
                    "status": "PRECHECK_COMPLETED",
                    "changed": changed,
                }
            self._mark(state, key, "EXECUTE_SUBMITTING")
            executed = self.provider.execute_upgrade(
                uid, spec.get("schedule_for_later", False), spec.get("scheduled_timestamp")
            )
            changed = changed or executed.get("changed", False)
            self._mark(state, key, "EXECUTING")
        elif phase == "EXECUTE_SUBMITTING":
            # A lost PATCH reply must not result in another commit request.
            status = str(self.provider.upgrade_status(uid).get("status", "")).upper()
            if status in {"DRAFT", "PENDING"}:
                raise CommandExecutionError(f"{key}: reconcile uncertain execution before retrying")
        monitored = self.provider.wait_upgrade(
            uid, lifecycle["upgrade_timeout_seconds"], lifecycle["poll_interval_seconds"]
        )
        self._mark(state, key, "UPGRADE_COMPLETED", upgradeStatus=monitored["upgradeStatus"])
        if stage == "upgrade":
            return {
                "component": key,
                "upgradeId": uid,
                "targetVersion": plan["targetVersion"],
                "status": "UPGRADE_COMPLETED",
                "changed": changed,
            }
        health = self._health(plan, ctype, options)
        self._mark(state, key, "COMPLETED", health=health)
        return {
            "component": key,
            "upgradeId": uid,
            "targetVersion": plan["targetVersion"],
            "status": "COMPLETED",
            "health": health,
            "changed": changed,
        }

    def _expand(self, components, target_version, domain_id):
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
                    item["name"] = "HOST:" + str(cluster.get("cluster_id", ""))
                    item["options"] = dict(spec.get("options") or {})
                    item["options"].update({k: v for k, v in cluster.items() if k != "name"})
                    expanded.append(item)
            else:
                spec.setdefault("name", spec["type"])
                expanded.append(spec)
        keys = set()
        for spec in expanded:
            if spec["name"] in keys:
                raise CommandExecutionError("Sequence component names must be unique")
            keys.add(spec["name"])
            target = spec.get("target_build") or spec.get("target_version") or target_version
            if target:
                _version(target)
            # No target: the newest depot bundle is chosen in _resolve_targets.
            spec["target_version"] = target or None
            spec["domain_id"] = spec.get("domain_id") or domain_id
            draft = spec.get("draft_mode")
            if draft is not None and boolean(draft) != (spec["type"] != "SDDC_MANAGER"):
                raise CommandExecutionError(
                    "SDDC_MANAGER requires direct mode; other components require drafts"
                )
            if boolean(spec.get("schedule_for_later", False)) and not spec.get(
                "scheduled_timestamp"
            ):
                raise CommandExecutionError("scheduled_timestamp is required")
            options = spec.get("options") or {}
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
            if set(options) - valid:
                raise CommandExecutionError(
                    f"Unsupported upgrade options: {sorted(set(options) - valid)}"
                )
            if "host_image" in spec:
                if spec["type"] != "HOST" or not options.get("cluster_id"):
                    raise CommandExecutionError("Host image import requires HOST and cluster_id")
            elif spec["type"] == "HOST" and not all(
                options.get(k) for k in ("cluster_id", "personality_id")
            ):
                raise CommandExecutionError("HOST requires cluster_id and personality_id")
        # Stable sort: components run in COMPONENT_ORDER; entries of the same type
        # (e.g. several HOST clusters) keep the order they were given in.
        expanded.sort(key=lambda spec: COMPONENT_ORDER.index(spec["type"]))
        return expanded

    def _resolve_targets(self, expanded, started, recorded):
        """Fill in the target of specs that have none; return name -> reason for those to skip.

        A component with checkpointed progress keeps its recorded target, so a newer depot
        build never changes an upgrade already under way. Otherwise the newest bundle in the
        depot is used. Components with ``skip_inapplicable`` and no depot bundle are skipped.
        """
        missing = [s for s in expanded if not s.get("target_version")]
        if not missing:
            return {}
        skipped = {}
        for spec in missing:
            name = spec["name"]
            target = recorded.get(name, started.get(name, {}).get("targetVersion"))
            if not target and name not in recorded:
                bundle = self.provider.latest_bundle(spec["type"])
                target = bundle.get("version") if bundle else None
            if target:
                self.log.info("Using target %s for %s", target, spec["name"])
                spec["target_version"] = target
            elif boolean(spec.get("skip_inapplicable", False)):
                skipped[spec["name"]] = "no bundle in the depot; component is not available"
            else:
                raise CommandExecutionError(f"No target configured for {spec['name']}")
        return skipped

    def _inapplicable(self, expanded, started, bundles):
        """Map name -> reason for ``skip_inapplicable`` specs that need no upgrade.

        Checkpointed components normally resume. A create attempt without an upgrade ID
        can be skipped when HCX is absent or SDDC Manager confirms the Edge datapath
        already completed for the selected bundle. Keep the saved submission intent.
        """
        wanted = [s for s in expanded if boolean(s.get("skip_inapplicable", False))]
        if not wanted:
            return {}
        skipped = {}
        for spec in wanted:
            checkpoint = started.get(spec["name"], {})
            phase = checkpoint.get("phase")
            check_unconfirmed_create = (
                spec["type"] in {"HCX", "NSX_EDGE"}
                and phase == "CREATING"
                and not checkpoint.get("upgradeId")
            )
            if phase and not check_unconfirmed_create:
                continue
            domain_id = spec["domain_id"] or self.provider.management_domain_id()
            bundle_id = bundles[spec["name"]]["id"]
            if (
                check_unconfirmed_create
                and spec["type"] == "NSX_EDGE"
                and (
                    checkpoint.get("domainId") != domain_id
                    or checkpoint.get("bundleId") != bundle_id
                )
            ):
                continue
            reason = self.provider.inapplicable_reason(
                spec["type"],
                domain_id,
                spec["target_version"],
                (spec.get("options") or {}).get("cluster_id"),
                bundle_id=bundle_id,
            )
            if reason:
                self.log.info("Skipping %s: %s", spec["name"], reason)
                skipped[spec["name"]] = reason
        return skipped

    def sequence(
        self,
        components,
        target_version=None,
        domain_id=None,
        lifecycle=None,
        dry_run=False,
        reset_checkpoint=False,
        create_only=False,
        sync_depot=False,
        stage="all",
        prepare_host_image=None,
    ):
        if stage not in STAGES:
            raise CommandExecutionError(f"Unsupported stage {stage!r}; use one of {STAGES}")
        dry_run, reset_checkpoint = boolean(dry_run), boolean(reset_checkpoint)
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
        expanded = self._expand(components, target_version, domain_id)
        if not expanded:
            return self.result(False, "All sequence components are disabled", sequence=[])
        if stage == "image" and (
            prepare_host_image is None or any("host_image" not in spec for spec in expanded)
        ):
            raise CommandExecutionError("The image stage requires host image configuration")
        if boolean(sync_depot) and not dry_run:
            # Refresh the catalog first so newly published bundles can be found below.
            self._sync_depot(life["depot_sync_timeout_seconds"], life["poll_interval_seconds"])
        if self._checkpoint_prefix:
            self.checkpoint_file = self._existing_auto_checkpoint()
        checkpoint = self._load()
        started = checkpoint["components"]
        skipped = self._resolve_targets(expanded, started, checkpoint.get("targets", {}))
        targets = {spec["name"]: spec["target_version"] for spec in expanded}
        if self._checkpoint_prefix and self.checkpoint_file is None and any(targets.values()):
            self.checkpoint_file = self._target_checkpoint(targets)
            started = self._load()["components"]
        bundles = {}
        for spec in expanded:
            if spec["name"] in skipped:
                continue
            bundle = self.provider.find_bundle(spec["type"], spec["target_version"])
            if not bundle:
                if boolean(spec.get("skip_inapplicable", False)) and not started.get(
                    spec["name"], {}
                ).get("phase"):
                    skipped[spec["name"]] = (
                        f"no upgrade bundle in the depot for target {spec['target_version']}"
                    )
                    self.log.info("Skipping %s: %s", spec["name"], skipped[spec["name"]])
                    continue
                raise CommandExecutionError(f"No bundle found for {spec['name']}")
            bundles[spec["name"]] = bundle
        candidates = [spec for spec in expanded if spec["name"] in bundles]
        skipped.update(self._inapplicable(candidates, started, bundles))
        marks = {n: {"component": n, "skipped": True, "reason": r} for n, r in skipped.items()}
        runnable = [spec for spec in candidates if spec["name"] not in skipped]
        if not runnable:
            reasons = ", ".join(f"{name} ({reason})" for name, reason in skipped.items())
            return self.result(
                False, f"VCF upgrade skipped for {reasons}", sequence=list(marks.values())
            )
        for spec in expanded:
            checkpoint_domain = (
                started.get(spec["name"], {}).get("domainId") if stage == "report" else None
            )
            spec["domain_id"] = (
                spec["domain_id"] or checkpoint_domain or self.provider.management_domain_id()
            )
        for spec in runnable:
            bundle = bundles[spec["name"]]
            options = spec.get("options") or {}
            if "host_image" in spec:
                # Payload validation does not submit a request. The real ID comes from the checkpoint.
                options = dict(options, personality_id="pending-image-import")
            self.provider.build_upgrade_payload(
                spec["domain_id"],
                bundle["id"],
                bundle["version"],
                spec["type"],
                draft_mode=spec.get("draft_mode"),
                schedule_for_later=spec.get("schedule_for_later", False),
                scheduled_timestamp=spec.get("scheduled_timestamp"),
                **options,
            )
        identity = {"endpoint": self.provider.client.base_url, "sequence": expanded}
        fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        if validating:
            state = self._load()
            if state.get("components") and state.get("fingerprint") != fingerprint:
                raise CommandExecutionError(
                    "Checkpoint belongs to a different endpoint, target or sequence"
                )
            results = list(marks.values())
            for spec in runnable:
                checkpoint = state.get("components", {}).get(spec["name"], {})
                if stage == "image":
                    results.append(
                        self._host_image(
                            spec, bundles[spec["name"]], state, prepare_host_image, dry_run=True
                        )
                    )
                elif checkpoint.get("phase") == "COMPLETED":
                    self._health(checkpoint, spec["type"], spec.get("options") or {})
                    results.append({"component": spec["name"], "skipped": True})
                else:
                    bundle = self.bundle_downloaded(
                        spec["type"], spec["target_version"], dry_run=True
                    )
                    results.append({"component": spec["name"], "dryRun": True, "bundle": bundle})
            changed = any(not result.get("skipped") for result in results)
            if not dry_run:  # validate step: reports what would run, changes nothing
                return self.result(
                    False,
                    "VCF upgrade validated: "
                    + ("pending " if changed else "nothing to do for ")
                    + ", ".join(spec["name"] for spec in runnable),
                    sequence=results,
                )
            comment = (
                "VCF upgrade sequence would run" if changed else "VCF upgrade already completed"
            )
            if stage == "image":
                comment = (
                    "VCF host image would be created and imported"
                    if changed
                    else "VCF host image already imported"
                )
            return self.result(changed, comment, sequence=results)
        with ExitStack() as locks:
            if self._checkpoint_prefix:
                # Serialize discovery across builds as well as writes to the selected file.
                locks.enter_context(self._lock(self._checkpoint_prefix[:-1]))
                current = self._existing_auto_checkpoint()
                if current and current != self.checkpoint_file:
                    raise CommandExecutionError("Automatic checkpoint changed; retry the upgrade")
            locks.enter_context(self._lock())
            state = self._load()
            if state.get("components"):
                if reset_checkpoint:
                    raise CommandExecutionError(
                        "Cannot reset a populated checkpoint; archive it after remote reconciliation"
                    )
                if state.get("fingerprint") != fingerprint:
                    raise CommandExecutionError(
                        "Checkpoint belongs to a different endpoint, target or sequence"
                    )
            state["fingerprint"] = fingerprint
            if self._checkpoint_prefix:
                state["targets"] = targets
            self._save(state)
            results = list(marks.values())
            for spec in runnable:
                if stage == "image":
                    results.append(
                        self._host_image(spec, bundles[spec["name"]], state, prepare_host_image)
                    )
                else:
                    results.append(
                        self._component(
                            spec,
                            spec["target_version"],
                            spec["domain_id"],
                            life,
                            state,
                            create_only,
                            stage,
                        )
                    )
        changed = any(r.get("changed") for r in results)
        comment = (
            "VCF upgrade creation ensured" if create_only else "VCF upgrade sequence completed"
        )
        if stage == "image":
            comment = "VCF host image imported" if changed else "VCF host image already imported"
        return self.result(changed, comment, sequence=results, checkpointFile=self.checkpoint_file)

    def full_upgrade(
        self,
        component_type,
        target_version,
        domain_id=None,
        bundle_timeout=14400,
        upgrade_timeout=43200,
        interval=60,
        schedule_for_later=False,
        scheduled_timestamp=None,
        draft_mode=None,
        dry_run=False,
        **options,
    ):
        """Use the same resumable workflow for a single component."""
        spec = {
            "type": component_type,
            "draft_mode": draft_mode,
            "schedule_for_later": schedule_for_later,
            "scheduled_timestamp": scheduled_timestamp,
            "options": options,
        }
        return self.sequence(
            [spec],
            target_version,
            domain_id,
            {
                "bundle_timeout_seconds": bundle_timeout,
                "upgrade_timeout_seconds": upgrade_timeout,
                "poll_interval_seconds": interval,
            },
            dry_run,
        )
