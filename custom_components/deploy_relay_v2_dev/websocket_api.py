"""Admin-only read-only V2 DEV test commands; never access V1 deployment."""
from __future__ import annotations

import asyncio
from functools import partial
import probatio
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pathlib import Path

from .source_ref_memory import SourceRefError, batch_source
from .remote_source import inspect_public_repository, inspect_repository_connection, inspect_source_head, inspect_source_choices, source_ref, GitReadAuthError, GitReadAuth
from .source_preflight import PreflightError
from .source_diagnostics import (SourceDiagnosticsError, classify_source_failure, resource_snapshot)
from .target_ownership import TargetClaimError, assess_target_claims

from . import backup_manager
from .const import DOMAIN, VERSION
from .operation_model import OperationContractError, OperationPhase
from .git_measurement_export import GitMeasurementError
from .project_catalog import CatalogError, v1_proposals, normalize_repo
from .settings import SettingsError
from .test_version_bump import increase_test_version, TestVersionError, REPOSITORY as TEST_REPO
import logging
from datetime import datetime, timezone
from time import monotonic

from .v1_source_bridge import last_prepare_metrics

_LOGGER = logging.getLogger(__name__)

# DRA V2 0.1.135: rebuilding the install plan reads every managed file of the
# frozen commit; large projects need more than the former 120 s.
PREPARE_TIMEOUT_SECONDS = 600
# Fixed, redacted reasons shown to the administrator (no paths, tokens or payloads).
_JOURNAL = "Unvollständiger früherer Installationsvorgang – Prüfung nötig"
PREPARE_REASONS = {
    "project already has running installation": "Für dieses Projekt läuft bereits eine Installation",
    "no project changes to install": "Keine Änderungen zu installieren",
    "unsafe transaction journal location": _JOURNAL,
    "invalid transaction journal directory": _JOURNAL,
    "transaction history exceeds review limit": "Installationsverlauf zu groß – Prüfung nötig",
    "unrecognized transaction journal entry": _JOURNAL,
    "source moved unexpectedly": "Quelle hat sich seit der Vorschau verändert",
    "source commit not verifiable": "Commit bei GitHub nicht bestätigt",
    "inventory_transient_exhausted": "GitHub antwortet beim Laden der Dateien nicht zuverlässig",
    "inventory_read_unavailable": "Dateien konnten nicht von GitHub gelesen werden",
    "pinned source ref required": "Kein fester Quellstand gewählt",
}
PREPARE_STAGE_REASONS = {
    "manifest": "deploy-relay.json fehlt oder ist ungültig",
    "inventory": "Dateien konnten nicht von GitHub gelesen werden",
    "local_comparison": "Vergleich mit den installierten Dateien nicht möglich",
}


def prepare_reason(err: BaseException) -> str:
    """Map a preparation failure to a fixed, redacted German reason."""
    text = str(err)
    if text in PREPARE_REASONS:
        return PREPARE_REASONS[text]
    if "journal" in text or "transaction" in text:
        return _JOURNAL
    return PREPARE_STAGE_REASONS.get(getattr(err, "check_stage", None) or "", "Installationsvorbereitung nicht möglich")


_REASON_CODES = {
    "project already has running installation": "running_installation",
    "no project changes to install": "no_changes",
    "source moved unexpectedly": "source_moved",
    "source commit not verifiable": "commit_unverified",
    "inventory_transient_exhausted": "github_unreliable",
    "inventory_read_unavailable": "github_read_failed",
    "pinned source ref required": "no_pinned_ref",
}


def prepare_reason_code(err: BaseException) -> str:
    text = str(err)
    if text in _REASON_CODES:
        return _REASON_CODES[text]
    if "journal" in text or "transaction" in text:
        return "transaction_journal"
    stage = getattr(err, "check_stage", None)
    return {"manifest": "manifest_invalid", "inventory": "github_read_failed",
            "local_comparison": "local_comparison_failed"}.get(stage or "", "other")


PREPARATION_LOG_MAX = 8


def _record_preparation(hass, runtime, project_key, outcome, reason_code, scope) -> None:
    """0.1.136: keep the last preparation runs (memory only) for the diagnostics export."""
    try:
        metrics = scope.get("metrics") or {}
        par = scope.get("par") or {}
        started = scope.get("started")
        core = runtime.settings.core_status()
        conf = runtime.settings.snapshot()
        entry = {
            "project_key": project_key, "outcome": outcome, "reason_code": reason_code,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "duration_ms": int((monotonic() - started) * 1000) if started else None,
            "inventory_ms": metrics.get("inventory_ms"),
            "local_comparison_ms": metrics.get("local_comparison_ms"),
            "files": metrics.get("files"), "downloaded": metrics.get("downloaded"),
            "from_cache": metrics.get("from_cache"),
            "io_concurrency": metrics.get("io_concurrency") or par.get("io_concurrency"),
            "max_workers": metrics.get("max_workers") or par.get("max_workers"),
            "configured_mode": conf.get("mode"),
            "available_cores": core.get("available_cores"),
        }
        log = hass.data.setdefault(DOMAIN, {}).setdefault("preparation_log", [])
        log.insert(0, entry)
        del log[PREPARATION_LOG_MAX:]
        _LOGGER.info("DRA V2 preparation %s: %s", outcome, {k: v for k, v in entry.items() if k != "at"})
    except Exception:  # diagnostics must never break the preparation answer
        pass


def _runtime(hass: HomeAssistant):
    state = hass.data.get(DOMAIN)
    return state.get("runtime") if isinstance(state, dict) else None


def _project_list(runtime):
    return [{**row, "token_configured": runtime.project_auth.status(row["repository"])["configured"],
             "token_suffix": runtime.project_auth.status(row["repository"])["suffix"]}
            for row in runtime.projects.list()]


async def _exportable_diagnostic(runtime, operations=None):
    """Single source of truth for UI eligibility, JSON and Git export.

    A later non-measurement preview must not hide an earlier successfully
    completed measurement. Failed and running operations cannot be exported.
    """
    suite = runtime.suite.summary()
    solo = runtime.measurement.summary()
    choices = [
        result for result in (suite, solo)
        if isinstance(result, dict) and isinstance(result.get("operation_id"), str)
    ]
    if not choices:
        return None
    if operations is None:
        operations = await runtime.registry.list(limit=12)
    # Prefer the newest completed diagnostic whose ID remains in registry.
    candidates = {result["operation_id"]: result for result in reversed(choices)}
    for record in operations:
        op_id = record.get("operation_id")
        if record.get("status") == "success" and op_id in candidates:
            # Defend against stale/unrelated in-memory data.
            live = await runtime.registry.get(str(op_id))
            if live is not None and live["status"] == "success":
                return candidates[op_id]
    return None


@websocket_api.websocket_command({probatio.Required("type"): "deploy_relay_v2_dev/test/state"})
@websocket_api.require_admin
@websocket_api.async_response
async def async_state(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Testlabor nicht gestartet")
        return
    current = await runtime.registry.list(limit=12)
    retained = await runtime.journal.list(limit=12)
    seen = {item["operation_id"] for item in current}
    operations = (current + [item for item in retained
                             if item["operation_id"] not in seen])[:12]
    eligible = await _exportable_diagnostic(runtime, current)
    connection.send_result(msg["id"], {
        "version": VERSION,
        "mode": "READ_ONLY_TEST",
        "operations": operations,
        "measurement": runtime.measurement.summary(),
        "suite": runtime.suite.summary(),
        "git_configured": runtime.git_export.configured,
        "central_export": runtime.git_export.status(),
        "diagnostics_export_ready": eligible is not None,
        "deployment_log_count": runtime.source_diagnostics.count(),
        "diagnostics_export_kind": eligible.get("mode") if eligible else None,
        "git_available": runtime.git_export.available,
        "git_read_configured": runtime.source_auth.configured,
        "projects": _project_list(runtime),
        "picker_batch_position": runtime.projects.picker_batch_position,
        "settings": runtime.settings.snapshot(),
        "settings_effective": runtime.settings.effective(),
        "cpu_status": runtime.settings.core_status(),
    })


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/test/measure",
    probatio.Required("request_id"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_measure(hass, connection, msg):
    """Separate opt-in measurement; never authorize mutation or background idle work."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Testlabor nicht gestartet")
        return
    try:
        receipt = await runtime.supervisor.start_preview(
            project_key="lab_readonly_preview",
            request_id=msg["request_id"],
            work=runtime.measurement.run,
        )
        runtime.measurement.claim(str(receipt["operation_id"]))
    except OperationContractError:
        connection.send_error(msg["id"], "busy", "Messlauf bereits aktiv oder ungueltig")
        return
    connection.send_result(msg["id"], receipt)




@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/test/multicore",
    probatio.Required("request_id"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_multicore(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Testlabor nicht gestartet")
        return
    try:
        receipt = await runtime.supervisor.start_preview(
            project_key="lab_readonly_preview",
            request_id=msg["request_id"],
            work=runtime.suite.run_multicore,
        )
        runtime.suite.claim(str(receipt["operation_id"]))
    except OperationContractError:
        connection.send_error(msg["id"], "busy", "Leseauftrag aktiv oder ungueltig")
        return
    connection.send_result(msg["id"], receipt)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/test/all",
    probatio.Required("request_id"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_all(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Testlabor nicht gestartet")
        return
    try:
        receipt = await runtime.supervisor.start_preview(
            project_key="lab_readonly_preview",
            request_id=msg["request_id"],
            work=runtime.suite.run_all,
        )
        runtime.suite.claim(str(receipt["operation_id"]))
    except OperationContractError:
        connection.send_error(msg["id"], "busy", "Gesamttest aktiv oder ungueltig")
        return
    connection.send_result(msg["id"], receipt)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/test/get",
    probatio.Required("operation_id"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_get(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Testlabor nicht gestartet")
        return
    try:
        record = await runtime.registry.get(msg["operation_id"])
    except OperationContractError:
        connection.send_error(msg["id"], "invalid_id", "Ungueltige Auftragskennung")
        return
    if record is None:
        record = await runtime.journal.get(msg["operation_id"])
    if record is None:
        connection.send_error(msg["id"], "not_found", "Auftrag nicht vorhanden")
        return
    connection.send_result(msg["id"], record)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/archive_repository/check",
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_archive_repository_check(hass, connection, msg):
    """Recheck saved private GitHub source; never return the secret."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Archivverwaltung nicht bereit")
        return
    try:
        status = await runtime.git_export.check_archive()
    except GitMeasurementError:
        connection.send_error(
            msg["id"], "archive_check_failed",
            "Privates Repository oder gespeicherter GitHub-Zugang nicht erreichbar.",
        )
        return
    connection.send_result(msg["id"], status)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/archive_repository/configure",
    probatio.Required("repository"): str,
    probatio.Required("token"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_archive_repository_configure(hass, connection, msg):
    """Accept secret only in one authenticated WS request; never echo it."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Archivverwaltung nicht bereit")
        return
    try:
        status = await runtime.git_export.configure_archive(
            msg["repository"], msg["token"],
        )
    except GitMeasurementError:
        connection.send_error(
            msg["id"], "archive_configuration_failed",
            "Privates Repository nicht erreichbar, Token ungueltig oder Speicherung fehlgeschlagen.",
        )
        return
    connection.send_result(msg["id"], status)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/archive_repository/set",
    probatio.Required("repository"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_archive_repository_set(hass, connection, msg):
    """Only admin-selected private archive; never choose a vendor default."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Archivverwaltung nicht bereit")
        return
    try:
        status = await runtime.git_export.set_repository(msg["repository"])
    except GitMeasurementError:
        connection.send_error(
            msg["id"], "invalid_archive_repository",
            "Export-Repository konnte nicht gespeichert werden. Laufenden Export prüfen.",
        )
        return
    connection.send_result(msg["id"], status)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/archive_repository/clear",
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_archive_repository_clear(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Archivverwaltung nicht bereit")
        return
    try:
        status = await runtime.git_export.clear_repository()
    except GitMeasurementError:
        connection.send_error(
            msg["id"], "archive_repository_locked",
            "Archivziel nicht entfernt: ein Export wartet auf Wiederholung.",
        )
        return
    connection.send_result(msg["id"], status)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/test/download_json",
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_download_json(hass, connection, msg):
    """Safe local download. No GitHub repository, token or queue is required."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Testlabor nicht gestartet")
        return
    summary = await _exportable_diagnostic(runtime)
    if summary is None:
        connection.send_error(
            msg["id"], "no_measurement",
            "Noch keine erfolgreich abgeschlossene exportierbare Diagnose vorhanden",
        )
        return
    try:
        document = runtime.git_export.local_download(summary, version=VERSION)
    except GitMeasurementError:
        connection.send_error(msg["id"], "invalid_diagnostics", "Diagnose nicht für den Download geeignet")
        return
    connection.send_result(msg["id"], document)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/test/git_export",
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_git_export(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Testlabor nicht gestartet")
        return
    summary = await _exportable_diagnostic(runtime)
    if summary is None:
        connection.send_error(
            msg["id"], "no_measurement",
            "Noch keine erfolgreich abgeschlossene exportierbare Diagnose vorhanden",
        )
        return
    try:
        result = await runtime.git_export.export(summary, version=VERSION)
    except GitMeasurementError:
        connection.send_error(
            msg["id"], "archive_export_failed",
            "Privater Zentralexport fehlgeschlagen. Zugang/Schreibrechte prüfen. "
            "Ein vorbereiteter Export bleibt lokal für einen erneuten Versuch erhalten.",
        )
        return
    connection.send_result(msg["id"], result)




@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/test/git_retry",
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_git_retry(hass, connection, msg):
    """Explicitly retry a locally retained report; never fabricate new export ID."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Zentralexport nicht bereit")
        return
    try:
        result = await runtime.git_export.retry_pending()
    except GitMeasurementError:
        connection.send_error(
            msg["id"], "archive_retry_failed",
            "Erneute private Übertragung fehlgeschlagen. Der lokale Export bleibt erhalten.",
        )
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/projects/list",
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_projects_list(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Projektverwaltung nicht bereit")
        return
    connection.send_result(msg["id"], {
        "projects": _project_list(runtime),
        "picker_batch_position": runtime.projects.picker_batch_position,
        "deployment_enabled": False,
        "backup_mutation_enabled": False,
    })


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/projects/v1_preview",
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_projects_v1_preview(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Projektverwaltung nicht bereit")
        return
    try:
        candidates = v1_proposals(hass.config_entries)
    except CatalogError:
        connection.send_error(msg["id"], "invalid_inventory", "V1-Projektliste nicht lesbar")
        return
    connection.send_result(msg["id"], {
        "candidates": candidates,
        "requires_confirmation": True,
        "credentials_copied": False,
    })


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/projects/import_v1",
    probatio.Required("repositories"): list,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_projects_import_v1(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Projektverwaltung nicht bereit")
        return
    try:
        result = await runtime.projects.import_v1(hass.config_entries, msg["repositories"])
    except CatalogError:
        connection.send_error(msg["id"], "import_failed", "Übernahme konnte nicht gespeichert werden")
        return
    connection.send_result(msg["id"], {**result, "projects": _project_list(runtime)})


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/projects/add",
    probatio.Required("repository"): str,
    probatio.Required("name"): str,
    probatio.Optional("note"): str,
    probatio.Optional("active"): bool,
    probatio.Optional("access_mode"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_projects_add(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Projektverwaltung nicht bereit")
        return
    try:
        record = await runtime.projects.add(msg["repository"], msg["name"],
                                            msg.get("note", ""), msg.get("active", True),
                                            msg.get("access_mode", "read_only"))
    except CatalogError:
        connection.send_error(msg["id"], "invalid_project", "Projekt konnte nicht angelegt werden")
        return
    connection.send_result(msg["id"], {
        "project": record, "projects": _project_list(runtime)
    })


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/projects/manage",
    probatio.Required("action"): str,
    probatio.Required("repository"): str,
    probatio.Optional("direction"): int,
    probatio.Optional("new_repository"): str,
    probatio.Optional("name"): str,
    probatio.Optional("note"): str,
    probatio.Optional("active"): bool,
    probatio.Optional("access_mode"): str,
    probatio.Optional("confirmed"): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_projects_manage(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Projektverwaltung nicht bereit")
        return
    try:
        action = msg["action"]
        if action == "move":
            await runtime.projects.move(msg["repository"], msg.get("direction", 0))
        elif action == "move_batch":
            if msg["repository"] != "__batch_picker__":
                raise CatalogError("invalid batch picker identity")
            await runtime.projects.move_picker_batch(msg.get("direction", 0))
        elif action == "configure":
            if not all(k in msg for k in ("new_repository", "name", "note", "active")):
                raise CatalogError("incomplete settings")
            old_repo = msg["repository"]
            new_repo = msg["new_repository"]
            if old_repo.casefold() != new_repo.casefold():
                # Reject unknown identities and check the new Git source before changing metadata.
                previous = next((p for p in runtime.projects.list()
                                 if p["repository"].casefold() == old_repo.casefold()), None)
                if previous is None:
                    raise CatalogError("unknown project")
                if runtime.source_scan_lock.locked():
                    raise CatalogError("source check busy")
                async with runtime.source_scan_lock:
                    try:
                        report = await asyncio.wait_for(inspect_public_repository(
                            async_get_clientsession(hass), Path(hass.config.path()), new_repo, "",
                            token=runtime.project_auth.token(old_repo) or runtime.source_auth.token), timeout=45)
                    except (PreflightError, TimeoutError, OSError, ValueError):
                        raise CatalogError("new repository unverified") from None
                if report.get("sources_verified") is not True or report.get("installation_enabled") is not False:
                    raise CatalogError("new repository unverified")
                await runtime.projects.configure(old_repo, new_repo,
                                                 msg["name"], msg["note"], msg["active"],
                                                 msg.get("access_mode"))
                try:
                    await runtime.project_auth.rename(old_repo, new_repo)
                except GitReadAuthError:
                    await runtime.projects.configure(new_repo, old_repo, previous["name"],
                                                     previous.get("note", ""), previous.get("active", True))
                    raise
            else:
                await runtime.projects.configure(old_repo, new_repo,
                                                 msg["name"], msg["note"], msg["active"],
                                                 msg.get("access_mode"))
        elif action == "remove":
            if msg.get("confirmed") is not True:
                raise CatalogError("confirmation required")
            if not any(p["repository"].casefold() == msg["repository"].casefold() for p in runtime.projects.list()):
                raise CatalogError("unknown project")
            await runtime.project_auth.delete(msg["repository"])
            await runtime.projects.remove(msg["repository"])
        else:
            raise CatalogError("unsupported action")
    except (CatalogError, GitReadAuthError):
        connection.send_error(msg["id"], "invalid_project_action", "Projektaktion abgelehnt")
        return
    connection.send_result(msg["id"], {"projects": _project_list(runtime),
                                       "picker_batch_position": runtime.projects.picker_batch_position,
                                       "installation_enabled": False})


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/projects/token",
    probatio.Required("repository"): str,
    probatio.Required("token"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_projects_token(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Projektverwaltung nicht bereit")
        return
    repository = msg["repository"]
    if not any(p["repository"].casefold() == repository.casefold() for p in runtime.projects.list()):
        connection.send_error(msg["id"], "not_registered", "Projekt nicht registriert")
        return
    try:
        await runtime.project_auth.save(repository, msg["token"])
    except (CatalogError, GitReadAuthError):
        connection.send_error(msg["id"], "invalid_credential", "Projekttoken nicht gespeichert")
        return
    connection.send_result(msg["id"], {"projects": _project_list(runtime)})


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/projects/retention",
    probatio.Required("repository"): str,
    probatio.Required("backup_retention"): int,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_projects_retention(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Projektverwaltung nicht bereit")
        return
    try:
        record = await runtime.projects.set_retention(
            msg["repository"], msg["backup_retention"],
        )
    except CatalogError:
        connection.send_error(msg["id"], "invalid_retention", "Sicherungsanzahl ungültig")
        return
    connection.send_result(msg["id"], {
        "project": record, "projects": _project_list(runtime),
        "backups_deleted": 0,
    })



async def _deployment_context(runtime, hass=None) -> dict:
    """Raw failure context for the export sanitizer; no tokens or paths."""
    batch = await runtime.batch.status()
    batch_ctx = None
    if isinstance(batch, dict) and batch.get("status") not in (None, "idle"):
        batch_ctx = {
            "status": batch.get("status"), "error_code": batch.get("error_code"),
            "check_stage": batch.get("check_stage"),
            "error_detail": batch.get("error_detail"),
            "error_cause": batch.get("error_cause"),
            "project_key": batch.get("project_key"),
            "current": int(batch.get("current") or 0),
            "total": int(batch.get("total") or 0),
        }
    jobs = []
    for job in (await runtime.deployment.list())[:8]:
        jobs.append({
            "operation_type": job.get("operation_type"),
            "project_key": job.get("project_key"),
            "status": job.get("status"), "phase": job.get("phase"),
            "error_family": job.get("error_family"),
            "created_at": job.get("created_at"),
            "finished_at": job.get("finished_at"),
            "restart_required": bool(job.get("restart_required")),
        })
    projects = [{"project_key": str(p["project_id"]),
                 "configured": bool(runtime.project_auth.status(p["repository"])["configured"])}
                for p in runtime.projects.list()]
    ctx = {"schema": "dra-v2-deployment-context.v1", "batch": batch_ctx,
           "jobs": jobs, "github_read": {
               "central_configured": bool(runtime.source_auth.configured),
               "projects": projects}}
    if hass is not None:
        state = hass.data.get(DOMAIN)
        ctx["preparations"] = list(state.get("preparation_log", [])) if isinstance(state, dict) else []
        try:
            ctx["resources"] = {**runtime.settings.parallelism(),
                                "configured_mode": runtime.settings.snapshot()["mode"],
                                "configured_worker_processes": runtime.settings.snapshot()["max_worker_processes"],
                                "available_cores": runtime.settings.core_status().get("available_cores"),
                                "worker_budget_enforced": runtime.settings.effective()["worker_budget_enforced"]}
        except Exception:
            ctx["resources"] = None
    return ctx


def _backup_folders(runtime) -> list[str]:
    return [str(p["project_id"]) for p in runtime.projects.list()]


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/backups/summary",
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_backups_summary(hass, connection, msg):
    """Read-only count and real disk usage per project backup folder."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Sicherungsverwaltung nicht bereit")
        return
    try:
        folders = _backup_folders(runtime)
        result = await hass.async_add_executor_job(partial(
            backup_manager.summary, Path(hass.config.config_dir), folders))
    except (CatalogError, backup_manager.BackupManagerError, OSError):
        connection.send_error(msg["id"], "backup_inventory_failed", "Sicherungen nicht lesbar")
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/backups/list",
    probatio.Required("project_folder"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_backups_list(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Sicherungsverwaltung nicht bereit")
        return
    try:
        result = await hass.async_add_executor_job(partial(
            backup_manager.project_inventory, Path(hass.config.config_dir),
            msg["project_folder"]))
        result["running"] = await runtime.deployment.project_active(msg["project_folder"])
    except (backup_manager.BackupManagerError, OSError):
        connection.send_error(msg["id"], "backup_inventory_failed", "Sicherungen nicht lesbar")
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/backups/delete",
    probatio.Required("project_folder"): str,
    probatio.Required("backup_ids"): list,
    probatio.Optional("include_newest", default=False): bool,
    probatio.Required("confirm"): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_backups_delete(hass, connection, msg):
    """Explicitly confirmed deletion of selected V2 backups; all or nothing."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Sicherungsverwaltung nicht bereit")
        return
    if msg["confirm"] is not True:
        connection.send_error(msg["id"], "not_confirmed", "Löschung nicht bestätigt")
        return
    folder = msg["project_folder"]
    if runtime.backup_lock.locked():
        connection.send_error(msg["id"], "backup_busy", "Sicherungsverwaltung beschäftigt")
        return
    async with runtime.backup_lock:
        if await runtime.deployment.project_active(folder):
            connection.send_error(msg["id"], "project_running",
                                  "Installation läuft – Löschen gesperrt")
            return
        active = await runtime.deployment.active_transaction_ids()
        try:
            result = await hass.async_add_executor_job(partial(
                backup_manager.delete_backups, Path(hass.config.config_dir), folder,
                list(msg["backup_ids"]), include_newest=msg["include_newest"],
                active_transactions=active))
        except backup_manager.BackupManagerError as err:
            connection.send_error(msg["id"], "backup_delete_refused", str(err))
            return
        except OSError:
            connection.send_error(msg["id"], "backup_delete_failed",
                                  "Löschen fehlgeschlagen – Liste neu laden")
            return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/backups/rotation_plan",
    probatio.Required("project_folder"): str,
    probatio.Required("retain"): int,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_backups_rotation_plan(hass, connection, msg):
    """Dry run: what the retention would delete right now (count and bytes)."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Sicherungsverwaltung nicht bereit")
        return
    active = await runtime.deployment.active_transaction_ids()
    try:
        result = await hass.async_add_executor_job(partial(
            backup_manager.rotation_plan, Path(hass.config.config_dir),
            msg["project_folder"], msg["retain"], active_transactions=active))
    except backup_manager.BackupManagerError as err:
        connection.send_error(msg["id"], "rotation_plan_refused", str(err))
        return
    except OSError:
        connection.send_error(msg["id"], "rotation_plan_failed", "Sicherungen nicht lesbar")
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/backups/rotate",
    probatio.Required("project_folder"): str,
    probatio.Required("retain"): int,
    probatio.Required("expected_ids"): list,
    probatio.Required("confirm"): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_backups_rotate(hass, connection, msg):
    """Apply the retention now, only for the plan the operator confirmed."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Sicherungsverwaltung nicht bereit")
        return
    if msg["confirm"] is not True:
        connection.send_error(msg["id"], "not_confirmed", "Aufräumen nicht bestätigt")
        return
    if len(msg["expected_ids"]) > 1000:
        connection.send_error(msg["id"], "rotation_refused", "Zu viele Sicherungen")
        return
    folder = msg["project_folder"]
    if runtime.backup_lock.locked():
        connection.send_error(msg["id"], "backup_busy", "Sicherungsverwaltung beschäftigt")
        return
    async with runtime.backup_lock:
        if await runtime.deployment.project_active(folder):
            connection.send_error(msg["id"], "project_running",
                                  "Installation läuft – Aufräumen gesperrt")
            return
        active = await runtime.deployment.active_transaction_ids()
        try:
            result = await hass.async_add_executor_job(partial(
                backup_manager.rotate_confirmed, Path(hass.config.config_dir), folder,
                msg["retain"], [str(i) for i in msg["expected_ids"]],
                active_transactions=active))
        except backup_manager.BackupManagerError as err:
            connection.send_error(msg["id"], "rotation_refused", str(err))
            return
        except OSError:
            connection.send_error(msg["id"], "rotation_failed",
                                  "Aufräumen fehlgeschlagen – Liste neu laden")
            return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/projects/auto_prune",
    probatio.Required("repository"): str,
    probatio.Required("enabled"): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_projects_auto_prune(hass, connection, msg):
    """Opt-in automatic rotation after successful installations."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Projektverwaltung nicht bereit")
        return
    try:
        record = await runtime.projects.set_auto_prune(msg["repository"], msg["enabled"])
    except CatalogError:
        connection.send_error(msg["id"], "invalid_auto_prune", "Einstellung nicht gespeichert")
        return
    connection.send_result(msg["id"], {"project": record, "projects": _project_list(runtime)})


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/settings/get",
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_settings_get(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Einstellungen nicht bereit")
        return
    connection.send_result(msg["id"], {
        "settings": runtime.settings.snapshot(),
        "effective": runtime.settings.effective(),
        "cpu_status": runtime.settings.core_status(),
    })


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/settings/save",
    probatio.Required("mode"): str,
    probatio.Required("max_readonly_jobs"): int,
    probatio.Required("max_worker_processes"): int,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_settings_save(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Einstellungen nicht bereit")
        return
    try:
        result = await runtime.settings.save({
            "mode": msg["mode"],
            "max_readonly_jobs": msg["max_readonly_jobs"],
            "max_worker_processes": msg["max_worker_processes"],
        })
    except SettingsError:
        connection.send_error(msg["id"], "invalid_settings", "Einstellungen nicht gespeichert")
        return
    connection.send_result(msg["id"], {
        "settings": result, "effective": runtime.settings.effective(),
        "cpu_status": runtime.settings.core_status()
    })


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/settings/ack_cpu_warning",
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_settings_ack_cpu_warning(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Einstellungen nicht bereit")
        return
    try:
        result = await runtime.settings.acknowledge_warning()
    except SettingsError:
        connection.send_error(msg["id"], "settings_failed", "Warnung konnte nicht bestätigt werden")
        return
    connection.send_result(msg["id"], {"cpu_status": result})


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/projects/preselect",
    probatio.Required("repository"): str,
    probatio.Required("enabled"): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_projects_preselect(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Projektverwaltung nicht bereit")
        return
    try:
        record = await runtime.projects.set_batch_preselect(
            msg["repository"], msg["enabled"])
    except CatalogError:
        connection.send_error(msg["id"], "invalid_project", "Vorauswahl nicht gespeichert")
        return
    connection.send_result(msg["id"], {
        "project": record, "projects": _project_list(runtime)
    })


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/batch/preview",
    probatio.Required("repositories"): list,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_batch_preview(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Projektverwaltung nicht bereit")
        return
    try:
        snapshot = runtime.projects.batch_preview(msg["repositories"])
    except CatalogError:
        connection.send_error(msg["id"], "invalid_selection", "Auswahl nicht gültig")
        return
    connection.send_result(msg["id"], snapshot)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/batch/prepare",
    probatio.Required("repositories"): list,
    probatio.Required("client_id"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_batch_install_prepare(hass, connection, msg):
    """Resolve pinned source commits on HA; client cannot supply deployment plans."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Sammelupdate nicht bereit")
        return
    try:
        chosen = runtime.projects.batch_preview(msg["repositories"])
        projects = chosen["selected"]
        if not 1 <= len(projects) <= 8:
            raise OperationContractError("invalid batch selection")
        # DRA self-updates are allowed in a batch, but the HA batch executor
        # verifies their exact target and orders them last (V1 before V2).
    except (CatalogError, OperationContractError, ValueError, TypeError):
        connection.send_error(msg["id"], "invalid_selection", "Projektauswahl für Installation ungültig")
        return
    if runtime.restart_pending or runtime.source_scan_lock.locked():
        connection.send_error(msg["id"], "busy", "Ein anderer Auftrag oder HA-Neustart ist aktiv")
        return
    current_project_key = None
    current_stage = "source_reference"
    try:
        async with runtime.source_scan_lock:
            async def verify():
                nonlocal current_project_key, current_stage
                specs = []
                for project in projects:
                    repository = project["repository"]
                    current_project_key = project["project_id"]
                    current_stage = "source_reference"
                    await runtime.batch.source_inspection_started(current_project_key)
                    token = runtime.project_auth.token(repository) or runtime.source_auth.token
                    choices = await inspect_source_choices(
                        async_get_clientsession(hass), repository,
                        token=token, expected_project_id=project["project_id"],
                    )
                    recommended = choices["recommended"]
                    memory = runtime.source_refs
                    ref, commit, origin = batch_source(
                        choices, memory.get(repository) if memory else None,
                        memory.batch_mode if memory else "recommended")
                    if commit is None:
                        commit = (await inspect_source_head(
                            async_get_clientsession(hass), repository, ref,
                            token=token))["commit"]
                    specs.append({"repository": repository, "project_id": project["project_id"],
                                  "ref": ref, "commit": commit, "token": token,
                                  "source_origin": origin,
                                  "recommended_ref": recommended["ref"]})
                current_stage = "batch_planning"
                return await runtime.batch.prepare(
                    specs, session=async_get_clientsession(hass),
                    config_root=Path(hass.config.config_dir),
                    client_id=msg["client_id"],
                )
            result = await asyncio.wait_for(verify(), timeout=240)
    except Exception as exc:
        # Never emit raw GitHub failures, secrets or filesystem paths to a UI.
        reason = (
            "timed_out" if isinstance(exc, TimeoutError) else
            "target_conflict" if isinstance(exc, OperationContractError) else
            "source_invalid" if isinstance(exc, PreflightError) else
            "preflight_failed"
        )
        observed = await runtime.batch.status()
        failed_project = observed.get("project_key") or current_project_key
        failed_stage = observed.get("check_stage") if observed.get("status") == "failed" else current_stage
        if failed_stage not in {"source_reference", "manifest", "inventory",
                                "local_comparison", "version_detection", "batch_planning"}:
            failed_stage = current_stage
        await runtime.batch.preparation_failed(
            reason, project_id=failed_project, check_stage=failed_stage,
            detail_code=(str(exc) if isinstance(exc, PreflightError) else
                         observed.get("error_detail")))
        connection.send_error(
            msg["id"], "batch_" + reason,
            "Sammelvorbereitung: " + (failed_project or "unbekanntes Projekt") +
            " · Prüfschritt " + failed_stage + " · " + reason +
            ". Keine Installation gestartet.")
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/batch/start",
    probatio.Required("challenge"): str,
    probatio.Required("client_id"): str,
    probatio.Required("confirm"): bool,
    probatio.Required("review_digest"): str,
    probatio.Required("review_confirm"): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_batch_install_start(hass, connection, msg):
    """Exactly one administrator consent starts the HA-owned sequence."""
    runtime = _runtime(hass)
    if runtime is None or runtime.restart_pending:
        connection.send_error(msg["id"], "not_ready", "Sammelauftrag nicht bereit")
        return
    try:
        result = await runtime.batch.start(
            challenge=msg["challenge"], client_id=msg["client_id"],
            confirm=msg["confirm"], review_digest=msg["review_digest"],
            review_confirm=msg["review_confirm"],
            session=async_get_clientsession(hass),
            config_root=Path(hass.config.config_dir),
            token_for_repository=lambda repo: (
                runtime.project_auth.token(repo) or runtime.source_auth.token),
            blocking_executor=hass.async_add_executor_job,
        )
    except (OperationContractError, ValueError, OSError):
        connection.send_error(msg["id"], "batch_not_confirmed",
                              "Sammelauftrag nicht angenommen. Serverstatus prüfen, nicht erneut senden.")
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/batch/discard",
    probatio.Required("challenge"): str,
    probatio.Required("client_id"): str,
    probatio.Required("confirm"): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_batch_install_discard(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Sammelvorbereitung nicht bereit")
        return
    try:
        result = await runtime.batch.discard(
            challenge=msg["challenge"], client_id=msg["client_id"],
            confirm=msg["confirm"])
    except (OperationContractError, ValueError):
        connection.send_error(msg["id"], "batch_discard_rejected",
                              "Vorbereitung konnte nicht sicher verworfen werden")
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/batch/status",
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_batch_install_status(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Sammelauftrag nicht bereit")
        return
    memory = runtime.source_refs
    connection.send_result(msg["id"], {
        **await runtime.batch.status(),
        "source_mode": memory.batch_mode if memory else "recommended"})


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/batch/takeover",
    probatio.Required("client_id"): str,
    probatio.Required("confirm"): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_batch_install_takeover(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Sammelauftrag nicht bereit")
        return
    try:
        snapshot = await runtime.batch.take_over(msg["client_id"], confirm=msg["confirm"])
    except (OperationContractError, ValueError):
        connection.send_error(msg["id"], "batch_expired", "Vorbereitung abgelaufen")
        return
    connection.send_result(msg["id"], snapshot)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/projects/connection_check",
    probatio.Required("repository"): str,
    probatio.Optional("draft"): bool,
    probatio.Optional("token"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_projects_connection_check(hass, connection, msg):
    """Read-only GitHub check, optionally for an UNSAVED repository and token.

    A draft token is scoped solely to this awaited GET request: no token
    persistence, no source diagnostics, no status echo, no filesystem writes.
    Existing registered-project calls keep their previous behavior.
    """
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Projektverwaltung nicht bereit")
        return
    try:
        repo = normalize_repo(msg["repository"])
    except CatalogError:
        connection.send_error(msg["id"], "invalid_repository", "Repositoryadresse ungültig")
        return
    draft = msg.get("draft") is True
    if not draft and not any(p["repository"].casefold() == repo.casefold() for p in runtime.projects.list()):
        connection.send_error(msg["id"], "not_registered", "Projekt nicht registriert")
        return
    if "token" in msg and (not draft or not GitReadAuth._valid_token(msg["token"])):
        connection.send_error(msg["id"], "invalid_credential", "GitHub-Token für Vorprüfung ungültig")
        return
    check_token = (msg.get("token") if draft and "token" in msg else
                   None if draft else
                   runtime.project_auth.token(repo) or runtime.source_auth.token)
    if runtime.source_scan_lock.locked():
        connection.send_error(msg["id"], "busy", "Eine GitHub-Prüfung läuft bereits")
        return
    try:
        async with runtime.source_scan_lock:
            result = await asyncio.wait_for(
                inspect_repository_connection(
                    async_get_clientsession(hass), repo,
                    token=check_token,
                ), timeout=20)
    except (PreflightError, TimeoutError, OSError, ValueError):
        connection.send_result(msg["id"], {
            "connected": False, "repository": repo,
            "reason": "Repository nicht erreichbar oder Zugriff verweigert",
            "write_tested": False,
        })
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/projects/source_choices",
    probatio.Required("repository"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_projects_source_choices(hass, connection, msg):
    """Show repository refs read-only; never authorize a deployment."""
    runtime = _runtime(hass)
    repo = msg["repository"]
    if runtime is None or not any(p["repository"] == repo and p.get("active", True)
                                  for p in runtime.projects.list()):
        connection.send_error(msg["id"], "invalid_project", "Projekt nicht aktiv")
        return
    # Branch/tag discovery is a small read-only request; it must not be
    # blocked by a long inventory scan on another project.
    try:
        async with runtime.source_choices_lock:
            result = await asyncio.wait_for(inspect_source_choices(
                async_get_clientsession(hass), repo,
                token=runtime.project_auth.token(repo) or runtime.source_auth.token,
                expected_project_id=next(p["project_id"] for p in runtime.projects.list()
                                         if p["repository"] == repo),
            ), timeout=45)
    except (PreflightError, TimeoutError, OSError, ValueError):
        connection.send_error(msg["id"], "source_choices_failed", "Git-Quellen konnten nicht geladen werden")
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/projects/source_head",
    probatio.Required("repository"): str,
    probatio.Optional("ref", default=""): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_projects_source_head(hass, connection, msg):
    """Fetch only remote SHA, without filesystem comparison or deployment."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Quelle nicht bereit")
        return
    repo = msg["repository"]
    if not any(p["repository"] == repo and p.get("active", True) for p in runtime.projects.list()):
        connection.send_error(msg["id"], "invalid_project", "Projekt nicht aktiv")
        return
    if runtime.source_scan_lock.locked():
        connection.send_error(msg["id"], "busy", "Eine Quellprüfung läuft")
        return
    try:
        async with runtime.source_scan_lock:
            result = await asyncio.wait_for(inspect_source_head(
                async_get_clientsession(hass), repo, msg["ref"],
                token=runtime.project_auth.token(repo) or runtime.source_auth.token,
            ), timeout=28)
    except (PreflightError, TimeoutError, OSError, ValueError):
        connection.send_error(msg["id"], "source_head_failed", "Git-Quellstand nicht abrufbar")
        return
    connection.send_result(msg["id"], result)


async def _inspect_source_preview(hass, runtime, repo: str, ref: str) -> dict:
    """Shared internal read-only source inspection; no connection ownership."""
    trace = runtime.source_diagnostics.begin()
    resources = resource_snapshot(runtime.settings)
    if (type(repo) is not str or not any(
        project["repository"].casefold() == repo.casefold()
        for project in _project_list(runtime)
    )):
        runtime.source_diagnostics.finish(
            trace, success=False, reason="source_unavailable", resources=resources)
        raise PreflightError("not_registered")
    runtime.source_diagnostics.bind_project(trace, repo)
    if runtime.source_scan_lock.locked():
        runtime.source_diagnostics.finish(
            trace, success=False, reason="source_unavailable", resources=resources)
        raise PreflightError("busy")
    try:
        async with runtime.source_scan_lock:
            report = await asyncio.wait_for(
                inspect_public_repository(
                    async_get_clientsession(hass),
                    Path(hass.config.path()),
                    repo,
                    ref, token=runtime.project_auth.token(repo) or runtime.source_auth.token,
                    stage_hook=lambda stage: runtime.source_diagnostics.stage(trace, stage),
                ),
                timeout=45,
            )
            runtime.source_diagnostics.stage(trace, "target_claims")
            if report.get("self_preview_readonly") is True:
                # The ownership/installer paths must continue rejecting self-targets.
                # An informational preview is NOT a target claim or authorization.
                report["target_claims"] = {
                    "schema": "dra-v2-dev-target-claims.v1",
                    "installation_enabled": False,
                    "exclusive_ownership_verified": False,
                    "cross_process_lock_verified": False,
                    "backup_verified": False,
                    "handover_required": True,
                    "self_target_protected": True,
                }
            else:
                report["target_claims"] = assess_target_claims([report])
    except asyncio.CancelledError:
        # ConfigEntry unloading cancels the task; no success and no mutation.
        runtime.source_diagnostics.finish(
            trace, success=False, reason="source_unavailable", resources=resources)
        raise
    except (PreflightError, TargetClaimError, TimeoutError, OSError, ValueError) as exc:
        runtime.source_diagnostics.finish(
            trace, success=False,
            reason=classify_source_failure(trace["stage"], exc), resources=resources)
        raise PreflightError("source_unavailable") from None
    except Exception:
        runtime.source_diagnostics.finish(
            trace, success=False, reason="unexpected_error", resources=resources)
        raise PreflightError("source_unavailable") from None
    runtime.source_diagnostics.finish(trace, success=True, resources=resources)
    return report


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/projects/source_preview",
    probatio.Required("repository"): str,
    probatio.Required("ref"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_projects_source_preview(hass, connection, msg):
    """Legacy read-only endpoint retained during controlled G2 transition."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Projektverwaltung nicht bereit")
        return
    try:
        report = await _inspect_source_preview(
            hass, runtime, msg["repository"], msg["ref"])
    except PreflightError:
        connection.send_error(
            msg["id"], "source_unavailable", "Quellprüfung nicht möglich")
        return
    connection.send_result(msg["id"], report)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/projects/source_job/start",
    probatio.Required("repository"): str,
    probatio.Required("ref"): str,
    probatio.Optional("connection_test", default=False): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_source_job_start(hass, connection, msg):
    """Accept a registered source and return a HA-owned read-only job ID."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Auftragsverwaltung nicht bereit")
        return
    repo = msg["repository"]
    if type(repo) is not str or not any(
        project["repository"].casefold() == repo.casefold()
        for project in _project_list(runtime)
    ):
        connection.send_error(msg["id"], "not_registered", "Projekt nicht registriert")
        return
    try:
        ref = source_ref(msg["ref"])
        snapshot = await runtime.source_preview_jobs.start(
            repo, ref, inspect=lambda: _inspect_source_preview(hass, runtime, repo, ref),
            connection_test=msg["connection_test"] is True,
        )
    except (PreflightError, ValueError):
        connection.send_error(msg["id"], "preview_unavailable", "Leseauftrag nicht möglich")
        return
    connection.send_result(msg["id"], snapshot)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/projects/source_job/status",
    probatio.Optional("operation_id", default=""): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_source_job_status(hass, connection, msg):
    """Return latest or exact bounded snapshot, independent of browser session."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Auftragsverwaltung nicht bereit")
        return
    try:
        identifier = msg["operation_id"]
        snapshot = (await runtime.source_preview_jobs.get(identifier)
                    if identifier else await runtime.source_preview_jobs.latest())
    except ValueError:
        connection.send_error(msg["id"], "invalid_operation", "Auftragskennung ungültig")
        return
    connection.send_result(msg["id"], {
        "schema": "dra-v2-source-preview-job-status.v1",
        "job": snapshot, "installation_enabled": False,
    })


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/projects/source_job/history",
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_source_job_history(hass, connection, msg):
    """History metadata only, NEVER reusable reports or Git identifiers."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Auftragshistorie nicht bereit")
        return
    try:
        records = await runtime.source_job_history.list()
    except Exception:
        connection.send_error(msg["id"], "history_unavailable", "Auftragshistorie nicht lesbar")
        return
    connection.send_result(msg["id"], {
        "schema": "dra-v2-source-job-history-result.v1",
        "records": records,
        "installation_enabled": False,
        "resume_allowed": False,
        "source_preview_saved": False,
    })


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/deployment/audit",
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_deployment_audit(hass, connection, msg):
    """Bounded real HA-owned V2 installation progress, never browser input."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Audit nicht bereit")
        return
    entries = runtime.deployment_audit.entries()
    connection.send_result(msg["id"], {
        "schema": "dra-v2-deployment-audit.v1",
        "records": entries,
        "count": len(entries),
    })


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/deployment/audit/export",
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_deployment_audit_export(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Audit nicht bereit")
        return
    if runtime.git_export.repository != "TheDaimos/Project-Log-And-Export":
        connection.send_error(msg["id"], "archive_not_approved",
                              "Privates zentrales Diagnosearchiv nicht ausgewählt")
        return
    try:
        if runtime.git_export.pending:
            result = await runtime.git_export.retry_pending()
            connection.send_result(msg["id"], {**result, "pending_retried": True})
            return
        rows = runtime.deployment_audit.entries()
        if not rows:
            connection.send_error(msg["id"], "no_audit", "Noch keine Installationsereignisse vorhanden")
            return
        result = await runtime.git_export.export(
            {"schema":"dra-v2-deployment-audit.v1",
             "records":rows,"count":len(rows)}, version=VERSION)
    except (GitMeasurementError, ValueError):
        connection.send_error(msg["id"], "audit_export_failed",
                              "Privater Audit-Export fehlgeschlagen")
        return
    connection.send_result(msg["id"], {**result, "pending_retried": False})


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/deployment/logs",
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_deployment_logs(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Diagnose nicht bereit")
        return
    connection.send_result(msg["id"], {
        "schema": "dra-v2-dev-deployment-logs.v1",
        "version": VERSION,
        "records": runtime.source_diagnostics.entries(),
        "count": runtime.source_diagnostics.count(),
        "installation_enabled": False,
    })


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/deployment/logs/clear",
    probatio.Required("confirm"): bool,
    probatio.Required("expected_run_id"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_deployment_logs_clear(hass, connection, msg):
    """Explicit administrative CAS clear of V2 in-memory preview logs only."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Diagnose nicht bereit")
        return
    if msg["confirm"] is not True:
        connection.send_error(msg["id"], "confirmation_required", "Löschen nicht bestätigt")
        return
    try:
        count = runtime.source_diagnostics.clear(expected_run_id=msg["expected_run_id"])
    except SourceDiagnosticsError:
        connection.send_error(msg["id"], "logs_changed", "Protokolle geändert – bitte neu laden")
        return
    connection.send_result(msg["id"], {
        "cleared": count, "remaining": 0, "archive_unchanged": True,
        "installation_enabled": False,
    })


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/deployment/logs/download",
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_deployment_logs_download(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Diagnose nicht bereit")
        return
    record = runtime.source_diagnostics.latest()
    if record is None:
        connection.send_error(msg["id"], "no_logs", "Noch keine Deployment-Prüfung vorhanden")
        return
    try:
        result = runtime.git_export.local_download(
            record, version=VERSION,
            deployment_context=await _deployment_context(runtime, hass))
    except (GitMeasurementError, CatalogError):
        connection.send_error(msg["id"], "invalid_logs", "Diagnose nicht exportierbar")
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/deployment/logs/export",
    probatio.Optional("g2_prepare", default=False): bool,
    probatio.Optional("g2_confirm", default=False): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_deployment_logs_export(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Diagnose nicht bereit")
        return
    # User-mandated exclusive private diagnostic destination.
    # No implicit configuration, fallback repository, or public upload.
    if runtime.git_export.repository != "TheDaimos/Project-Log-And-Export":
        connection.send_error(msg["id"], "archive_not_approved",
                              "Privates zentrales Diagnosearchiv nicht ausgewählt")
        return
    try:
        # Retrying an already persisted archive report MUST work even after
        # an HA restart, when transient source diagnostics may be empty.
        # Existing queued bytes take precedence over the new live report.
        if not msg["g2_prepare"] and not msg["g2_confirm"] and runtime.git_export.pending:
            result = await runtime.git_export.retry_pending()
            connection.send_result(msg["id"], {**result, "pending_retried": True})
            return
        record = runtime.source_diagnostics.latest()
        if record is None:
            connection.send_error(msg["id"], "no_logs",
                                  "Noch keine Deployment-Prüfung vorhanden")
            return
        if msg["g2_prepare"]:
            # DEV-only, explicitly confirmed and exclusively private:
            # persist the real sanitized diagnostic but do not send to GitHub.
            # No existing pending report may be replaced.
            if not msg["g2_confirm"] or runtime.git_export.pending:
                connection.send_error(msg["id"], "retry_test_not_allowed",
                                      "G2-Prüfung benötigt Bestätigung und leere Warteschlange")
                return
            source_repository = runtime.source_diagnostics.private_repository_for(record["run_id"])
            result = await runtime.git_export.prepare_retry_test(
                record, version=VERSION, private_source_repository=source_repository)
            connection.send_result(msg["id"], result)
            return
        if msg["g2_confirm"]:
            connection.send_error(msg["id"], "invalid_confirmation",
                                  "G2-Bestätigung nur im Prüfmodus zulässig")
            return
        source_repository = runtime.source_diagnostics.private_repository_for(record["run_id"])
        result = await runtime.git_export.export(
            record, version=VERSION, private_source_repository=source_repository,
            deployment_context=await _deployment_context(runtime, hass))
    except (GitMeasurementError, CatalogError):
        connection.send_error(msg["id"], "archive_export_failed",
                              "Privater Diagnoseexport fehlgeschlagen")
        return
    connection.send_result(msg["id"], {**result, "pending_retried": False})


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/git_read/configure",
    probatio.Required("token"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_git_read_configure(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "V2-GitHub-Lesezugang nicht bereit")
        return
    try:
        await runtime.source_auth.configure(msg["token"])
    except GitReadAuthError:
        connection.send_error(msg["id"], "invalid_credential", "Lesezugang nicht gespeichert")
        return
    connection.send_result(msg["id"], {
        "configured": runtime.source_auth.configured
    })


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/git_read/clear",
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_git_read_clear(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "V2-GitHub-Lesezugang nicht bereit")
        return
    try:
        await runtime.source_auth.clear()
    except GitReadAuthError:
        connection.send_error(msg["id"], "credential_error", "Lesezugang nicht zurückgesetzt")
        return
    connection.send_result(msg["id"], {"configured": False})


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/deployment/sessions",
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_install_sessions(hass, connection, msg):
    """Discover active HA-owned project sessions on a newly opened device."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Sitzungsverwaltung nicht bereit")
        return
    known = {p["project_id"]:p["repository"] for p in runtime.projects.list()
             if p.get("active") is True}
    sessions = await runtime.deployment.active_sessions()
    summaries = [{**item, "repository":known[item["project_id"]]}
                 for item in sessions if item["project_id"] in known]
    connection.send_result(msg["id"], {
        "schema":"dra-v2-sessions.v1", "sessions":summaries,
    })


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/deployment/control",
    probatio.Required("repository"): str,
    probatio.Required("client_id"): str,
    probatio.Optional("take_over", default=False): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_install_control(hass, connection, msg):
    """Exclusive display-side operator with explicit cross-device takeover."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Sitzungsverwaltung nicht bereit")
        return
    projects = [p for p in runtime.projects.list()
                if p["repository"].casefold() == msg["repository"].casefold()
                and p.get("active") is True]
    if len(projects) != 1:
        connection.send_error(msg["id"], "not_permitted", "Projekt nicht aktiv")
        return
    try:
        result = await runtime.deployment.control(
            projects[0]["project_id"], msg["client_id"], take_over=msg["take_over"])
    except OperationContractError:
        connection.send_error(msg["id"], "invalid_controller", "Bedienungssitzung ungültig")
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/deployment/prepare",
    probatio.Optional("test_delay_seconds", default=0): int,
    probatio.Required("repository"): str,
    probatio.Required("ref"): str,
    probatio.Required("commit"): str,
    probatio.Required("client_id"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_install_prepare(hass, connection, msg):
    """Rebuild a real, immutable V1 install plan; do not write anything."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Auftragsverwaltung nicht bereit")
        return
    repository = msg["repository"]
    projects = [p for p in runtime.projects.list()
                if p["repository"].casefold() == repository.casefold()
                and p.get("active") is True]
    if len(projects) != 1:
        connection.send_error(msg["id"], "not_permitted", "Projekt nicht zur Installation freigegeben")
        return
    project = projects[0]
    if project["project_id"] in {"deploy_relay", "deploy_relay_v2_dev", "deploy_relay_agent_v2_dev"}:
        connection.send_error(msg["id"], "self_update_blocked", "Selbstupdate nicht verfügbar")
        return
    try:
        await runtime.deployment.require_controller(project["project_id"], msg["client_id"])
    except OperationContractError:
        connection.send_error(msg["id"], "controller_required", "Bedienung auf anderem Gerät aktiv")
        return
    if runtime.source_scan_lock.locked():
        connection.send_error(msg["id"], "busy", "Eine Quellprüfung läuft bereits")
        return
    try:
        ref = source_ref(msg["ref"])
        if not ref:
            raise ValueError("pinned source ref required")
        par = runtime.settings.parallelism()
        metrics = {}
        last_prepare_metrics.set(metrics)
        started = monotonic()
        async with runtime.source_scan_lock:
            report = await asyncio.wait_for(
                runtime.deployment.prepare(
                    session=async_get_clientsession(hass), repository=repository,
                    source_ref=ref, source_commit=msg["commit"],
                    expected_project_id=project["project_id"],
                    config_root=Path(hass.config.config_dir),
                    token=runtime.project_auth.token(repository) or runtime.source_auth.token,
                    test_delay_seconds=msg["test_delay_seconds"],
                    io_concurrency=par["io_concurrency"], max_workers=par["max_workers"],
                ), timeout=PREPARE_TIMEOUT_SECONDS)
    except TimeoutError:
        _record_preparation(hass, runtime, project["project_id"], "timeout", "timeout", locals())
        _LOGGER.warning("DRA V2 install preparation exceeded %s s", PREPARE_TIMEOUT_SECONDS)
        connection.send_error(msg["id"], "preparation_timeout",
                              f"Zeitlimit überschritten ({PREPARE_TIMEOUT_SECONDS // 60} min) – Quelle zu groß oder GitHub zu langsam")
        return
    except (OperationContractError, ValueError, OSError) as err:
        reason = prepare_reason(err)
        _record_preparation(hass, runtime, project["project_id"], "failed", prepare_reason_code(err), locals())
        _LOGGER.warning("DRA V2 install preparation refused: %s", reason)
        connection.send_error(msg["id"], "preparation_failed", reason)
        return
    except Exception:
        _record_preparation(hass, runtime, project["project_id"], "failed", "source_unavailable", locals())
        _LOGGER.warning("DRA V2 install preparation: source unavailable")
        connection.send_error(msg["id"], "source_unavailable", "Quelle nicht verfügbar")
        return
    _record_preparation(hass, runtime, project["project_id"], "success", None, locals())
    connection.send_result(msg["id"], report)


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/deployment/prepared_status",
    probatio.Required("repository"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_install_prepared_status(hass, connection, msg):
    """Read one project's pending V1-backed plan from any authenticated device."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Auftragsverwaltung nicht bereit")
        return
    repository = msg["repository"]
    projects = [p for p in runtime.projects.list()
                if p["repository"].casefold() == repository.casefold()
                and p.get("active") is True]
    if len(projects) != 1:
        connection.send_error(msg["id"], "not_permitted", "Projekt nicht aktiv")
        return
    project = projects[0]
    if project["project_id"] in {"deploy_relay", "deploy_relay_v2_dev", "deploy_relay_agent_v2_dev"}:
        connection.send_result(msg["id"], {"schema": "dra-v2-prepared-status.v1", "preparation": None})
        return
    prepared = await runtime.deployment.pending_status(project["project_id"])
    connection.send_result(msg["id"], {
        "schema": "dra-v2-prepared-status.v1", "preparation": prepared,
    })


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/deployment/start",
    probatio.Required("client_id"): str,
    probatio.Required("challenge"): str,
    probatio.Required("repository"): str,
    probatio.Required("commit"): str,
    probatio.Required("confirm"): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_install_start(hass, connection, msg):
    """Consume exactly one backend-generated confirmation before any V1 write."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Auftragsverwaltung nicht bereit")
        return
    if runtime.restart_pending:
        connection.send_error(msg["id"], "restart_pending", "HA-Neustart bereits angefordert")
        return
    repository = msg["repository"]
    permitted = any(
        p["repository"].casefold() == repository.casefold()
        and p.get("active") is True
        and p.get("project_id") not in {"deploy_relay", "deploy_relay_v2_dev", "deploy_relay_agent_v2_dev"}
        for p in runtime.projects.list()
    )
    if not permitted or msg["confirm"] is not True:
        connection.send_error(msg["id"], "not_permitted", "Installationsfreigabe fehlt")
        return
    project = next(p for p in runtime.projects.list()
                   if p["repository"].casefold() == repository.casefold())
    try:
        await runtime.deployment.require_controller(project["project_id"], msg["client_id"])
    except OperationContractError:
        connection.send_error(msg["id"], "controller_required", "Bedienung auf anderem Gerät aktiv")
        return
    try:
        snapshot = await runtime.deployment.confirm(
            challenge=msg["challenge"], repository=repository,
            commit=msg["commit"], confirm=True,
            session=async_get_clientsession(hass),
            config_root=Path(hass.config.config_dir),
            token=runtime.project_auth.token(repository) or runtime.source_auth.token,
            blocking_executor=hass.async_add_executor_job,
        )
    except (OperationContractError, ValueError, OSError):
        connection.send_error(msg["id"], "confirmation_failed", "Installationsfreigabe abgelaufen oder ungültig")
        return
    connection.send_result(msg["id"], {"schema": "dra-v2-install-start.v1", "job": snapshot})


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/deployment/status",
    probatio.Optional("operation_id", default=""): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_install_status(hass, connection, msg):
    """Only HA owns the transaction; polling has no side effects."""
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Auftragsverwaltung nicht bereit")
        return
    try:
        snapshot = (await runtime.deployment.get(msg["operation_id"])
                    if msg["operation_id"] else await runtime.deployment.latest())
    except (OperationContractError, ValueError):
        connection.send_error(msg["id"], "invalid_operation", "Auftragskennung ungültig")
        return
    jobs = await runtime.deployment.list()
    restart_summary = await runtime.deployment.restart_summary()
    restart_summary["restart_requested"] = runtime.restart_pending
    # Admin-only, bounded display names: observers can identify the project
    # before /test/state or the project picker has loaded on another device.
    keys = {job.get("project_key") for job in jobs
            if isinstance(job, dict) and isinstance(job.get("project_key"), str)}
    names = {p["project_id"]: str(p.get("name") or p["project_id"])[:100]
             for p in runtime.projects.list() if p["project_id"] in keys}
    connection.send_result(msg["id"], {
        "schema": "dra-v2-install-status.v1",
        "job": snapshot,
        "jobs": jobs,
        "project_names": names,
        "restart_summary": restart_summary,
    })


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/deployment/restart",
    probatio.Required("operation_id"): str,
    probatio.Required("confirm"): bool,
    probatio.Required("client_id"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_deployment_restart(hass, connection, msg):
    """Restart HA only after a distinct administrator confirmation and verified V1 success.

    Browser UI status, an old audit receipt or an arbitrary project ID never
    authorize a restart. A pending/running installation always blocks it.
    """
    runtime = _runtime(hass)
    if runtime is None or msg["confirm"] is not True:
        connection.send_error(msg["id"], "not_confirmed", "Neustart nicht bestätigt")
        return
    operation_id = msg["operation_id"]
    if (len(operation_id) != 32 or
        any(ch not in "0123456789abcdef" for ch in operation_id)):
        connection.send_error(msg["id"], "invalid_operation", "Ungültige Auftragskennung")
        return
    async with runtime.restart_lock:
        if runtime.restart_pending:
            connection.send_error(msg["id"], "restart_pending", "Neustart bereits angefordert")
            return
        try:
            job = await runtime.deployment.get(operation_id)
            jobs = await runtime.deployment.list()
        except (OperationContractError, ValueError):
            connection.send_error(msg["id"], "invalid_operation", "Auftrag nicht verfügbar")
            return
        if (job is None or job.get("status") != "success" or
            job.get("phase") != "complete" or job.get("restart_required") is not True):
            connection.send_error(msg["id"], "not_permitted",
                                  "Kein erfolgreiches Update mit Neustartbedarf")
            return
        active = {"queued", "running", "waiting_for_resource", "cancel_requested"}
        if any(row.get("status") in active for row in jobs):
            connection.send_error(msg["id"], "deployment_active",
                                  "Es laufen noch Installationsaufträge")
            return
        runtime.restart_pending = True
        try:
            # Standard HA core service; never call hass.async_stop directly.
            # The service request is queued without blocking its own restart.
            await hass.services.async_call("homeassistant", "restart", {}, blocking=False)
        except Exception:
            runtime.restart_pending = False
            connection.send_error(msg["id"], "restart_failed",
                                  "Home-Assistant-Neustart konnte nicht angefordert werden")
            return
        connection.send_result(msg["id"], {
            "schema": "dra-v2-restart-request.v1",
            "operation_id": operation_id,
            "restart_requested": True,
        })


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/test/version/increment",
    probatio.Required("confirm"): bool,
    probatio.Optional("file_count", default=1): int,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_test_version_increment(hass, connection, msg):
    """Explicit administrator write to the single isolated fixture only."""
    runtime = _runtime(hass)
    if runtime is None or msg["confirm"] is not True:
        connection.send_error(msg["id"], "not_confirmed", "Bestätigung erforderlich")
        return
    # No repository, branch, file path, or content may come from the client.
    token = runtime.project_auth.token(TEST_REPO)
    try:
        result = await increase_test_version(async_get_clientsession(hass), token,
                                             file_count=msg["file_count"])
    except TestVersionError:
        connection.send_error(msg["id"], "test_version_failed",
                              "Teststand konnte nicht erhöht werden. GitHub-Zugang und Datei prüfen.")
        return
    memory = runtime.source_refs
    connection.send_result(msg["id"], {
        **result, "remembered": memory.get(repo) if memory else None})


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/projects/source_ref_remember",
    probatio.Required("repository"): str,
    probatio.Required("ref"): str,
    probatio.Required("recommended_ref"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_projects_source_ref_remember(hass, connection, msg):
    """Persist the panel preselection only; never authorize a deployment."""
    runtime = _runtime(hass)
    repo = msg["repository"]
    if runtime is None or runtime.source_refs is None or not any(
            p["repository"] == repo and p.get("active", True)
            for p in runtime.projects.list()):
        connection.send_error(msg["id"], "invalid_project", "Projekt nicht aktiv")
        return
    try:
        await runtime.source_refs.remember(repo, msg["ref"], msg["recommended_ref"])
    except (SourceRefError, OSError):
        connection.send_error(msg["id"], "source_ref_not_saved", "Auswahl nicht gespeichert")
        return
    connection.send_result(msg["id"], {"saved": True})


@websocket_api.websocket_command({
    probatio.Required("type"): "deploy_relay_v2_dev/batch/source_mode",
    probatio.Required("mode"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def async_batch_source_mode(hass, connection, msg):
    """Store which reference a batch uses; never prepares or installs."""
    runtime = _runtime(hass)
    if runtime is None or runtime.source_refs is None:
        connection.send_error(msg["id"], "not_ready", "Sammelupdate nicht bereit")
        return
    if (await runtime.batch.status()).get("status") in (
            "inspecting_sources", "preparing", "prepared", "queued", "running"):
        connection.send_error(msg["id"], "busy", "Erst den laufenden Sammelauftrag abschließen")
        return
    try:
        await runtime.source_refs.set_batch_mode(msg["mode"])
    except (SourceRefError, OSError):
        connection.send_error(msg["id"], "source_mode_not_saved", "Einstellung nicht gespeichert")
        return
    connection.send_result(msg["id"], {"mode": runtime.source_refs.batch_mode})


def async_register_commands(hass: HomeAssistant) -> None:
    state = hass.data.setdefault(DOMAIN, {})
    if state.get("commands_registered"):
        return
    for handler in (async_state, async_measure, async_multicore,
                    async_all, async_get, async_git_export, async_git_retry,
                    async_projects_list, async_projects_v1_preview,
                    async_projects_import_v1, async_projects_add, async_projects_manage,
                    async_projects_token,
                    async_projects_retention, async_projects_preselect,
                    async_projects_auto_prune, async_backups_summary,
                    async_backups_list, async_backups_delete,
                    async_backups_rotation_plan, async_backups_rotate,
                    async_settings_get, async_settings_save, async_settings_ack_cpu_warning,
                    async_batch_preview, async_batch_install_prepare, async_batch_install_start,
                    async_batch_install_status, async_batch_install_takeover,
                    async_batch_install_discard,
                    async_projects_connection_check,
                    async_projects_source_choices, async_projects_source_head,
                    async_projects_source_ref_remember,
                    async_batch_source_mode,
                    async_projects_source_preview,
                    async_source_job_start, async_source_job_status,
                    async_source_job_history,
                    async_deployment_audit,
                    async_deployment_audit_export,
                    async_deployment_logs, async_deployment_logs_download,
                    async_deployment_logs_export, async_deployment_logs_clear,
                    async_git_read_configure, async_git_read_clear,
                    async_archive_repository_set, async_archive_repository_clear,
                    async_archive_repository_configure,
                    async_archive_repository_check,
                    async_test_version_increment,
                    async_install_sessions, async_install_control, async_install_prepare, async_install_prepared_status, async_install_start, async_install_status,
                    async_deployment_restart,
                    async_download_json):
        websocket_api.async_register_command(hass, handler)
    state["commands_registered"] = True
