"""DRA V2 development lab: harmless read-only tasks on an existing HA-DEV.

This integration is separate from the deploy_relay V1 integration.
Project installation runs through the reused V1 engine behind explicit admin
confirmations. Backup management (inventory, manual deletion and opt-in
rotation) is limited to the V2-owned backup area.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import partial
import asyncio
import logging
from pathlib import Path

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import backup_manager
from .const import DOMAIN
from .operation_registry import OperationRegistry
from .server_deployment_jobs import ServerDeploymentJobs
from .deployment_audit import DeploymentAudit
from .deployment_coordinator import DeploymentCoordinator
from .operation_journal import JournalError, OperationJournal
from .batch_installation import BatchDeployment
from .git_measurement_export import GitMeasurementError, MeasurementGitExport
from .project_catalog import CatalogError, ProjectCatalog
from .settings import SettingsError, V2Settings
from .remote_source import GitReadAuth, GitReadAuthError, ProjectReadAuth
from .readonly_task_supervisor import ReadOnlyTaskSupervisor
from .source_ref_memory import SourceRefError, SourceRefMemory
from .source_diagnostics import SourceDiagnosticLog
from .source_preview_jobs import SourcePreviewJobs
from .source_job_history import SourceJobHistory, SourceJobHistoryError
from .readonly_benchmark import ReadOnlyMeasurement, ReadOnlySuite
from .ha_preview_task_factory import PreviewTaskFactory
from .panel import async_register_panel, async_remove_panel
from .websocket_api import async_register_commands

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class LabRuntime:
    registry: OperationRegistry
    supervisor: ReadOnlyTaskSupervisor
    journal: OperationJournal
    measurement: ReadOnlyMeasurement
    suite: ReadOnlySuite
    git_export: MeasurementGitExport
    projects: ProjectCatalog
    settings: V2Settings
    source_scan_lock: asyncio.Lock
    source_choices_lock: asyncio.Lock
    source_auth: GitReadAuth
    project_auth: ProjectReadAuth
    source_diagnostics: SourceDiagnosticLog
    source_preview_jobs: SourcePreviewJobs
    source_job_history: SourceJobHistory
    deployment: DeploymentCoordinator
    batch: BatchDeployment
    deployment_audit: DeploymentAudit
    backup_lock: asyncio.Lock
    # A single confirmed restart request is accepted per HA runtime.
    restart_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    restart_pending: bool = False
    source_refs: SourceRefMemory | None = None


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Create a fresh, read-only lab for a single config entry."""
    store = hass.data.setdefault(DOMAIN, {})
    if "runtime" in store:
        return False
    # Fixed, private-to-this-integration .storage key; fail closed on any
    # unreadable/incompatible record instead of overwriting evidence.
    journal = OperationJournal(Store(hass, 1, "deploy_relay_v2_dev.journal"))
    try:
        await journal.load()
    except JournalError:
        return False
    git_export = MeasurementGitExport(
        Store(hass, 1, "deploy_relay_v2_dev.archive_queue"),
        async_get_clientsession(hass),
        credential_store=Store(hass, 1, "deploy_relay_v2_dev.archive_credentials"),
    )
    try:
        await git_export.load()
    except GitMeasurementError:
        # Corrupt local export queue must never be silently overwritten or forwarded.
        # A damaged configuration is never silently overwritten.
        pass
    projects = ProjectCatalog(Store(hass, 1, "deploy_relay_v2_dev.projects"))
    try:
        await projects.load()
    except CatalogError:
        # Damaged project metadata must not be silently replaced.
        return False
    settings = V2Settings(Store(hass, 1, "deploy_relay_v2_dev.settings"))
    try:
        await settings.load()
        await settings.startup_check()
    except SettingsError:
        return False
    source_auth = GitReadAuth(Store(hass, 1, "deploy_relay_v2_dev.git_read_auth"))
    try:
        await source_auth.load()
    except GitReadAuthError:
        # Do not silently overwrite damaged credentials.
        return False
    project_auth = ProjectReadAuth(Store(hass, 1, "deploy_relay_v2_dev.project_read_auth"))
    try:
        await project_auth.load()
    except GitReadAuthError:
        return False
    source_refs = SourceRefMemory(Store(hass, 1, "deploy_relay_v2_dev.source_refs"))
    try:
        await source_refs.load()
    except SourceRefError:
        # Comfort data must never block the setup; it stays untouched.
        _LOGGER.warning("DRA V2 stored source selection is unreadable and ignored")
    source_job_history = SourceJobHistory(
        Store(hass, 1, "deploy_relay_v2_dev.source_job_history"))
    try:
        await source_job_history.load()
    except SourceJobHistoryError:
        # Never silently erase inconsistent persistent history.
        return False
    measurement = ReadOnlyMeasurement()
    suite = ReadOnlySuite(measurement)
    registry = OperationRegistry(max_completed=12, max_readonly=1)
    supervisor = ReadOnlyTaskSupervisor(
        registry,
        PreviewTaskFactory(hass, entry),
        on_registered=journal.capture,
        on_terminal=journal.capture,
    )
    # Dedicated V2 write-job owner: never use the read-only G2 journal,
    # which deliberately accepts only preview records.
    # A maximum of four independent, non-overlapping V1 transactions.
    # Registry capacity AND target-boundary reservations both apply.
    write_registry = OperationRegistry(max_completed=12, max_readonly=1,
                                       max_mutating=4)
    deployment_audit = DeploymentAudit(
        Store(hass, 1, "deploy_relay_v2_dev.deployment_audit"))
    try:
        await deployment_audit.load()
    except ValueError:
        # Never silently discard an unreadable persisted audit trail.
        return False

    backup_lock = asyncio.Lock()

    async def _save_deployment_audit(snapshot):
        await deployment_audit.save()
        await _rotate_after_success(snapshot)

    async def _rotate_after_success(snapshot):
        """Opt-in rotation after a verified successful installation only."""
        if not isinstance(snapshot, dict) or snapshot.get("status") != "success":
            return
        folder = snapshot.get("project_key")
        try:
            project = next((p for p in projects.list()
                            if p.get("project_id") == folder), None)
        except CatalogError:
            return
        if project is None or project.get("auto_prune") is not True:
            return
        config_root = Path(hass.config.config_dir)
        async with backup_lock:
            try:
                removed = await hass.async_add_executor_job(
                    partial(backup_manager.rotate, config_root, folder,
                            project["backup_retention"]))
            except backup_manager.BackupManagerError:
                _LOGGER.warning("DRA V2 backup rotation skipped for %s", folder)
                return
        if removed:
            _LOGGER.info("DRA V2 backup rotation removed %d backup(s) for %s",
                         len(removed), folder)

    write_jobs = ServerDeploymentJobs(
        write_registry,
        lambda coroutine: hass.async_create_background_task(
            coroutine, "Deploy Relay V2 server deployment", eager_start=False,
        ),
        audit=deployment_audit,
        on_terminal=_save_deployment_audit,
    )
    deployment = DeploymentCoordinator(write_jobs)
    batch = BatchDeployment(write_jobs, lambda coroutine: hass.async_create_background_task(
        coroutine, "Deploy Relay V2 batch", eager_start=False))
    runtime = LabRuntime(registry=registry, supervisor=supervisor, journal=journal,
                         measurement=measurement, suite=suite, git_export=git_export,
                         projects=projects, settings=settings,
                         source_scan_lock=asyncio.Lock(), source_choices_lock=asyncio.Lock(),
                         source_auth=source_auth,
                         project_auth=project_auth,
                         source_diagnostics=SourceDiagnosticLog(),
                         source_preview_jobs=SourcePreviewJobs(
                             PreviewTaskFactory(hass, entry), history=source_job_history),
                         source_job_history=source_job_history,
                         source_refs=source_refs,
                         deployment=deployment, batch=batch,
                         deployment_audit=deployment_audit,
                         backup_lock=backup_lock)
    store["runtime"] = runtime
    try:
        async_register_commands(hass)
        await async_register_panel(hass)
    except Exception:
        await batch.close()
        await deployment.close()
        await runtime.source_preview_jobs.close()
        await supervisor.close()
        store.pop("runtime", None)
        raise
    entry.runtime_data = runtime
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Stop only our read-only lab tasks; never touch V1 state."""
    store = hass.data.get(DOMAIN)
    runtime = store.get("runtime") if isinstance(store, dict) else None
    if runtime is not None:
        # Mutations must finish their V1 journal/rollback before entry unload.
        await runtime.batch.close()
        await runtime.deployment.close()
        await runtime.source_preview_jobs.close()
        await runtime.supervisor.close()
    async_remove_panel(hass)
    if isinstance(store, dict):
        store.pop("runtime", None)
    return True
