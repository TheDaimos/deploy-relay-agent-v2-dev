"""HA-owned bounded sequential batch of frozen V1 deployment plans.

A browser can only request an explicitly confirmed batch. All individual
transactions continue to use ServerDeploymentJobs and its V1 rollback/journal.
There is deliberately no all-project rollback after a prior project succeeded.
"""
from __future__ import annotations

import asyncio
from hashlib import sha256
import json
from dataclasses import dataclass
from pathlib import Path
from secrets import token_hex
from time import monotonic
from typing import Any, Callable

from .deployment_coordinator import _require_resolved_v1_transactions
from .batch_version_summary import prepared_version_summary
from .operation_model import OperationContractError
from .server_deployment_jobs import ServerDeploymentJobs
from .v1_source_bridge import INVENTORY_CAUSES, PreparedV1Source, prepare_frozen_v1_source
from .v1_engine.planner import build_plan, _paths_overlap

MAX_BATCH_PROJECTS = 8
LIFETIME_SECONDS = 900

# Mirrors DRA V1's self-update-last contract. The active V2 runtime must
# remain the final writer: no later batch entry may depend on replaced code.
SELF_UPDATE_TARGETS = {
    "deploy_relay": ("thedaimos/deploy-relay-agent-dev",
                     "custom_components/deploy_relay", 1),
    "deploy_relay_agent_v2_dev": ("thedaimos/deploy-relay-agent-v2-dev",
                                  "custom_components/deploy_relay_v2_dev", 2),
    "deploy_relay_v2_dev": ("thedaimos/deploy-relay-agent-v2-dev",
                            "custom_components/deploy_relay_v2_dev", 2),
}


def _priority(project_id: str) -> int:
    return SELF_UPDATE_TARGETS.get(project_id, ("", "", 0))[2]


def _verify_self_update_plan(item: dict[str, str], plan: Any, manifest: Any) -> None:
    project_id = item["project_id"]
    repo = item["repository"].casefold()
    self_contract = SELF_UPDATE_TARGETS.get(project_id)
    # A DRA repository cannot impersonate a normal project to bypass the
    # ordering rule. Likewise a DRA project ID cannot point to another repo.
    recognized_repo = {contract[0] for contract in SELF_UPDATE_TARGETS.values()}
    if self_contract is None:
        own_targets = {contract[1] for contract in SELF_UPDATE_TARGETS.values()}
        targets = [g.target.casefold() for g in plan.groups]
        if repo in recognized_repo or any(
            _paths_overlap(target, own) for target in targets for own in own_targets
        ):
            raise OperationContractError("self-update identity or target mismatch")
        return
    expected_repo, expected_target, _ = self_contract
    if repo != expected_repo:
        raise OperationContractError("self-update repository mismatch")
    targets = [g.target.casefold() for g in plan.groups]
    if targets != [expected_target] or str(manifest.after_install.value) != "home_assistant_restart":
        raise OperationContractError("self-update target or restart policy invalid")



@dataclass(frozen=True)
class BatchPlanItem:
    repository: str
    project_id: str
    commit: str
    source_ref: str
    prepared: PreparedV1Source


class BatchDeployment:
    def __init__(self, jobs: ServerDeploymentJobs, task_factory: Callable) -> None:
        if not isinstance(jobs, ServerDeploymentJobs) or not callable(task_factory):
            raise OperationContractError("HA batch task owner required")
        self._jobs = jobs
        self._spawn = task_factory
        self._lock = asyncio.Lock()
        self._pending: tuple[BatchPlanItem, ...] = ()
        self._challenge: str | None = None
        self._expires_at = 0.0
        self._controller: str | None = None
        self._controller_expiry = 0.0
        self._state: dict[str, Any] | None = None
        self._task: asyncio.Task | None = None
        self._closed = False

    @staticmethod
    def _client(value: str) -> None:
        if type(value) is not str or len(value) != 32 or any(ch not in "0123456789abcdef" for ch in value):
            raise OperationContractError("invalid batch controller")

    @staticmethod
    def _review_digest(items: list[dict[str, Any]]) -> str:
        """Bind the operator's approval to every displayed frozen project row."""
        canonical = [{
            field: item.get(field)
            for field in ("repository", "project_key", "source_ref", "source_commit",
                          "installed_version", "new_version", "version_marker",
                          "version_status", "add", "change", "remove", "status",
                          "source_origin", "recommended_ref")
        } for item in items]
        raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=True).encode("ascii")
        return sha256(raw).hexdigest()

    def _snapshot(self) -> dict[str, Any]:
        if self._state is None:
            return {"schema": "dra-v2-batch-status.v1", "status": "idle", "items": []}
        # Never return V1 objects, tokens or mutable state to a browser.
        return {**self._state, "items": [dict(item) for item in self._state["items"]]}

    async def status(self) -> dict[str, Any]:
        # Read-only snapshot must remain available while prepare() holds the
        # mutation lock across slow network/inventory checks.
        # All mutations execute on the same HA event loop.
        return self._snapshot()

    async def source_inspection_started(self, project_id: str) -> None:
        """Expose HA-owned progress before frozen V1 planning begins.

        No tokens, full GitHub responses or local paths enter the status.
        """
        if type(project_id) is not str or not project_id or len(project_id)>64:
            raise OperationContractError("invalid inspected project")
        async with self._lock:
            if self._closed or self._task is not None and not self._task.done():
                raise OperationContractError("batch not available")
            if self._pending and self._challenge and monotonic() < self._expires_at:
                raise OperationContractError("previous batch awaiting explicit review")
            if not self._state or self._state.get("status") != "inspecting_sources":
                self._state = {
                    "schema": "dra-v2-batch-status.v1",
                    "status": "inspecting_sources", "batch_id": None, "items": [],
                    "current": 0, "total": 0, "confirmation_required": False,
                    "project_key": project_id, "check_stage": "source_reference",
                    "error_code": None,
                }
            else:
                self._state["project_key"] = project_id

    async def preparation_failed(self, reason: str, *,
                                 project_id: str | None = None,
                                 check_stage: str | None = None,
                                 detail_code: str | None = None) -> None:
        """Publish scoped safe terminal result for any read-only batch failure."""
        if reason not in {"source_unavailable", "source_invalid", "timed_out",
                          "target_conflict", "preflight_failed"}:
            reason = "preflight_failed"
        if check_stage not in {"source_reference", "manifest", "inventory",
                              "local_comparison", "version_detection",
                              "batch_planning"}:
            check_stage = "batch_planning"
        async with self._lock:
            if self._state and self._state.get("status") in ("preparing","inspecting_sources"):
                self._state["status"] = "failed"
                self._state["error_code"] = reason
                self._state["check_stage"] = check_stage
                allowed_details = {
                    "github_http_authentication", "github_http_forbidden",
                    "github_http_not_found", "github_http_rate_limited",
                    "invalid deployment recommendation",
                    "invalid recommendation blob", "invalid recommendation format",
                    "invalid recommended reference", "missing default branch",
                    "repository mismatch", "invalid source entry",
                    "GitHub response could not be verified",
                    "invalid GitHub JSON",
                    "inventory_file_limit", "inventory_byte_limit",
                    "inventory_duplicate_paths", "inventory_directory_cycle",
                    "inventory_unsafe_path", "inventory_read_unavailable",
                    "inventory_transient_exhausted",
                }
                self._state["error_detail"] = (
                    detail_code if detail_code in allowed_details else None
                )
                if project_id and type(project_id) is str and len(project_id) <= 64:
                    self._state["project_key"] = project_id
                self._state["confirmation_required"] = False
                self._pending = ()
                self._challenge = None

    async def prepare(self, specs: list[dict[str, str]], *, session: Any,
                      config_root: Path, client_id: str) -> dict[str, Any]:
        """Verify every requested exact SHA and local target, without writing."""
        self._client(client_id)
        if (type(specs) is not list or not 1 <= len(specs) <= MAX_BATCH_PROJECTS or
            not isinstance(config_root, Path) or config_root.is_symlink()):
            raise OperationContractError("invalid batch selection")
        async with self._lock:
            if self._closed or (self._task and not self._task.done()):
                raise OperationContractError("batch already running or closed")
            self._pending = ()
            self._challenge = None
            self._state = {
                "schema": "dra-v2-batch-status.v1", "status": "preparing",
                "batch_id": None, "items": [], "current": 0,
                "total": len(specs), "confirmation_required": False,
                "project_key": None, "check_stage": "batch_planning",
                "error_code": None,
            }
            try:
                active_ids = await self._jobs.active_transaction_ids()
                await asyncio.to_thread(_require_resolved_v1_transactions, config_root, active_ids)
                plans: list[BatchPlanItem] = []
                display: list[dict[str, Any]] = []
                targets: list[str] = []
                seen: set[str] = set()
                for item in sorted(specs, key=lambda entry:
                                   _priority(entry.get("project_id", "")) if isinstance(entry, dict) else 0):
                    if (type(item) is not dict or
                        set(item) - {"source_origin", "recommended_ref"} !=
                        {"repository", "project_id", "ref", "commit", "token"} or
                        type(item["repository"]) is not str or
                        item["repository"].casefold() in seen):
                        raise OperationContractError("invalid batch project")
                    seen.add(item["repository"].casefold())
                    self._state["project_key"] = item["project_id"]
                    self._state["check_stage"] = "manifest"
                    if await self._jobs.project_active(item["project_id"]):
                        raise OperationContractError("project installation already active")
                    frozen = await prepare_frozen_v1_source(
                        session=session, repository=item["repository"],
                        source_ref=item["ref"], source_commit=item["commit"],
                        expected_project_id=item["project_id"],
                        config_root=config_root, token=item["token"],
                    )
                    self._state["check_stage"] = "batch_planning"
                    changed = (frozen.preview.add_count + frozen.preview.change_count +
                               frozen.preview.remove_count)
                    # Validate self-update identity and exact own integration
                    # target even when the new version has no file differences.
                    plan = build_plan(frozen.manifest, source_ref=item["ref"],
                                      source_commit=item["commit"])
                    _verify_self_update_plan(item, plan, frozen.manifest)
                    if changed:
                        group_targets = [g.target.casefold() for g in plan.groups]
                        if any(_paths_overlap(a, b) for a in group_targets for b in targets):
                            raise OperationContractError("batch target overlap")
                        targets.extend(group_targets)
                        plans.append(BatchPlanItem(item["repository"], item["project_id"],
                                                   item["commit"], item["ref"], frozen))
                    self._state["check_stage"] = "version_detection"
                    versions = await prepared_version_summary(
                        frozen, config_root=config_root
                    )
                    display.append({
                        **versions,
                        "repository": item["repository"], "project_key": item["project_id"],
                        "source_ref": item["ref"], "source_commit": item["commit"],
                        "source_origin": item.get("source_origin", "recommended"),
                        "recommended_ref": item.get("recommended_ref", item["ref"]),
                        "add": frozen.preview.add_count, "change": frozen.preview.change_count,
                        "remove": frozen.preview.remove_count,
                        "unchanged": frozen.preview.unchanged_count,
                        "status": "prepared" if changed else "up_to_date",
                        "operation_id": None,
                    })
                    self._state["current"] = len(display)
                    self._state["items"] = list(display)
                self._state = {"schema": "dra-v2-batch-status.v1",
                               "status": "prepared" if plans else "up_to_date",
                               "batch_id": None, "items": display,
                               "review_digest": self._review_digest(display),
                               "review_required": bool(plans),
                               "current": 0, "total": len(plans),
                               "confirmation_required": bool(plans)}
                if not plans:
                    return {"schema": "dra-v2-batch-preparation.v1",
                            "preparation": self._snapshot(), "challenge": None}
                self._pending = tuple(plans)
                self._challenge = token_hex(16)
                self._expires_at = monotonic() + LIFETIME_SECONDS
                self._controller = client_id
                self._controller_expiry = self._expires_at
                return {"schema": "dra-v2-batch-preparation.v1",
                        "preparation": self._snapshot(), "challenge": self._challenge,
                        "expires_in_seconds": LIFETIME_SECONDS}
            except Exception as exc:
                # Never leave a permanently "preparing" state after a failed
                # source read or V1 safety check. No installation was started.
                self._pending = ()
                self._challenge = None
                self._state["status"] = "failed"
                self._state["confirmation_required"] = False
                stage = getattr(exc, "check_stage", None)
                if stage in ("source_reference", "manifest", "inventory",
                             "local_comparison", "version_detection"):
                    self._state["check_stage"] = stage
                self._state["error_detail"] = (
                    str(exc) if str(exc) in {
                        "inventory_file_limit", "inventory_byte_limit",
                        "inventory_duplicate_paths", "inventory_directory_cycle",
                        "inventory_unsafe_path", "inventory_read_unavailable",
                        "inventory_transient_exhausted",
                    } else None)
                cause = getattr(exc, "cause", None)
                self._state["error_cause"] = cause if cause in INVENTORY_CAUSES else None
                self._state["error_code"] = (
                    "timed_out" if isinstance(exc, TimeoutError) else
                    "target_conflict" if isinstance(exc, OperationContractError) else
                    "source_invalid" if stage is not None else "preflight_failed"
                )
                raise

    async def take_over(self, client_id: str, *, confirm: bool) -> dict[str, Any]:
        self._client(client_id)
        if confirm is not True:
            raise OperationContractError("explicit batch control required")
        async with self._lock:
            if self._closed or self._challenge is None or monotonic() >= self._expires_at:
                raise OperationContractError("batch preparation expired")
            self._controller = client_id
            self._controller_expiry = self._expires_at
            return {"schema": "dra-v2-batch-preparation.v1",
                    "preparation": self._snapshot(), "challenge": self._challenge,
                    "expires_in_seconds": int(self._expires_at - monotonic())}

    async def discard(self, *, challenge: str, client_id: str,
                      confirm: bool) -> dict[str, object]:
        """Revoke a reviewed but not started batch; never touch project files."""
        self._client(client_id)
        async with self._lock:
            if (self._closed or confirm is not True or
                type(challenge) is not str or challenge != self._challenge or
                self._controller != client_id or
                not self._state or self._state.get("status") != "prepared" or
                monotonic() >= self._expires_at):
                raise OperationContractError("batch discard invalid")
            self._challenge = None
            self._pending = ()
            self._controller = None
            self._state["status"] = "cancelled"
            self._state["review_required"] = False
            self._state["confirmation_required"] = False
            return {"schema": "dra-v2-batch-discard.v1", "status": "cancelled"}

    async def start(self, *, challenge: str, client_id: str, confirm: bool,
                    review_digest: str, review_confirm: bool,
                    session: Any, config_root: Path,
                    token_for_repository: Callable[[str], str | None],
                    blocking_executor: Any) -> dict[str, Any]:
        self._client(client_id)
        async with self._lock:
            if (self._closed or confirm is not True or review_confirm is not True or
                type(review_digest) is not str or len(review_digest) != 64 or
                not self._state or self._state.get("status") != "prepared" or
                review_digest != self._state.get("review_digest") or
                review_digest != self._review_digest(self._state["items"]) or
                type(challenge) is not str or
                challenge != self._challenge or
                self._controller != client_id or
                monotonic() >= self._expires_at or
                self._task is not None and not self._task.done() or
                not self._pending):
                raise OperationContractError("batch confirmation invalid or consumed")
            plans = self._pending
            self._pending = ()
            self._challenge = None
            self._controller = None
            self._state["batch_id"] = token_hex(16)
            self._state["status"] = "queued"
            self._state["review_required"] = False
            self._state["confirmation_required"] = False
            batch_id = self._state["batch_id"]

            async def run() -> None:
                try:
                    self._state["status"] = "running"
                    for index, plan in enumerate(plans):
                        # No other write job may still be running when this
                        # component replaces its own source files.
                        if _priority(plan.project_id) == 2 and await self._jobs.active():
                            self._state["status"] = "stopped"
                            return
                        row = next(item for item in self._state["items"]
                                   if item["project_key"] == plan.project_id)
                        row["status"] = "admitting"
                        try:
                            receipt = await self._jobs.start_verified(
                                manifest=plan.prepared.manifest,
                                inventory=plan.prepared.inventory,
                                preview=plan.prepared.preview,
                                session=session, config_root=config_root,
                                request_id=token_hex(16),
                                token=token_for_repository(plan.repository),
                                blocking_executor=blocking_executor,
                            )
                            row["operation_id"] = receipt["operation_id"]
                            row["status"] = "running"
                            terminal = await self._jobs.wait_completion(receipt["operation_id"])
                            row["status"] = terminal["status"]
                            self._state["current"] = index + 1
                            if terminal["status"] != "success":
                                self._state["status"] = "stopped"
                                return
                        except Exception:
                            row["status"] = "admission_failed"
                            self._state["status"] = "stopped"
                            return
                    self._state["status"] = "success"
                except asyncio.CancelledError:
                    self._state["status"] = "interrupted"
                    raise

            coroutine = run()
            try:
                task = self._spawn(coroutine)
                if not isinstance(task, asyncio.Task):
                    raise OperationContractError("batch task owner unavailable")
            except Exception:
                coroutine.close()
                self._state["status"] = "admission_failed"
                raise OperationContractError("batch task could not start") from None
            self._task = task
            return {"schema": "dra-v2-batch-start.v1", "batch_id": batch_id,
                    "status": "queued"}

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            self._pending = ()
            self._challenge = None
            task = self._task
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
