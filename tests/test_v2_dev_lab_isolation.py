"""Guard against accidentally deploying V2 over DRA V1 on the same HA-DEV."""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
V1_PATH = "custom_components/deploy_relay"
LAB_PATH = "custom_components/deploy_relay_v2_dev"
LAB_ROOT = ROOT / LAB_PATH


class LabIsolationContracts(unittest.TestCase):
    def test_manifest_only_installs_separate_test_directory(self):
        manifest = json.loads((ROOT / "deploy-relay.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["schema"], "deploy-relay.deployment.v1")
        self.assertEqual(manifest["source"]["repository"], "TheDaimos/deploy-relay-agent-v2-dev")
        self.assertEqual(manifest["source"]["mode"], "repository_contents")
        self.assertEqual(manifest["deployment"]["root"], "/config")
        groups = manifest["deployment"]["groups"]
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["source"], LAB_PATH)
        self.assertEqual(groups[0]["target"], LAB_PATH)
        self.assertEqual(groups[0]["mode"], "replace_directory")
        self.assertEqual(manifest["project"]["id"], "deploy_relay_agent_v2_dev")
        self.assertIs(manifest["policy"]["allow_symlinks"], False)
        self.assertEqual(manifest["lifecycle"]["after_install"], "home_assistant_restart")
        self.assertTrue(all(not g["target"].startswith(V1_PATH + "/") for g in groups))

    def test_ha_integration_domain_is_not_v1_domain(self):
        manifest = json.loads((LAB_ROOT / "manifest.json").read_text(encoding="utf-8"))
        v1 = json.loads((ROOT / V1_PATH / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["domain"], "deploy_relay_v2_dev")
        self.assertNotEqual(manifest["domain"], v1["domain"])
        self.assertTrue(manifest["single_config_entry"])
        self.assertEqual(manifest["requirements"], [])

    def test_frontend_and_websocket_namespace_is_unique(self):
        const = (LAB_ROOT / "const.py").read_text(encoding="utf-8")
        sockets = (LAB_ROOT / "websocket_api.py").read_text(encoding="utf-8")
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        self.assertIn('PANEL_PATH: Final = "dra-v2-dev-lab"', const)
        self.assertIn('STATIC_PATH: Final = "/dra_v2_dev_static"', const)
        self.assertIn('PANEL_ELEMENT: Final = "dra-v2-dev-lab-panel"', const)
        self.assertEqual(len(re.findall(r'probatio.Required\("type"\): "deploy_relay_v2_dev/test/', sockets)), 9)
        self.assertEqual(len(re.findall(r'probatio.Required\("type"\): "deploy_relay_v2_dev/projects/', sockets)), 16)
        self.assertEqual(sockets.count("@websocket_api.require_admin"), 58)
        self.assertNotIn('"deploy_relay/panel/', sockets)
        self.assertNotIn('"deploy_relay/panel/', frontend)
        self.assertNotIn("deploy-relay-panel", frontend)
        self.assertNotIn("deploy-relay-diagnostics-panel", frontend)

    def test_no_other_integration_can_be_deployed_by_this_manifest(self):
        manifest = json.loads((ROOT / "deploy-relay.json").read_text(encoding="utf-8"))
        approved_files = list(LAB_ROOT.rglob("*"))
        self.assertTrue(approved_files)
        # bac7c58 deliberately reserved 3000 files for the self-update manifest.
        self.assertEqual(manifest["policy"]["max_files"], 3000,
                         "Self-update manifest file reservation")
        self.assertTrue((LAB_ROOT / "target_presence.py").is_file())
        self.assertTrue((LAB_ROOT / "server_deployment_jobs.py").is_file())
        self.assertTrue((LAB_ROOT / "v1_source_bridge.py").is_file())
        self.assertTrue((LAB_ROOT / "parallel_preview.py").is_file())
        self.assertTrue((LAB_ROOT / "deployment_coordinator.py").is_file())
        engine = LAB_ROOT / "v1_engine"
        self.assertTrue((engine / "deployment.py").is_file())
        self.assertTrue((engine / "const.py").is_file())
        self.assertEqual(len([p for p in engine.glob("*.py") if p.is_file()]), 15)
        self.assertNotIn("from custom_components.deploy_relay", (engine / "deployment.py").read_text(encoding="utf-8"))
        self.assertIn("DEPLOY_DATA_DIR", (engine / "deployment.py").read_text(encoding="utf-8"))
        self.assertLessEqual(len([f for f in approved_files if f.is_file() and "__pycache__" not in f.parts and f.suffix != ".pyc"]), manifest["policy"]["max_files"])
        self.assertLessEqual(sum(f.stat().st_size for f in approved_files if f.is_file()),
                             manifest["policy"]["max_uncompressed_bytes"])
        for item in approved_files:
            self.assertFalse(item.is_symlink())
            self.assertTrue(item.resolve().is_relative_to(LAB_ROOT.resolve()))

    def test_no_mutating_ws_or_v1_registry_access(self):
        source = (LAB_ROOT / "websocket_api.py").read_text(encoding="utf-8")
        for forbidden in (
            "deployment_lock", "async_execute_deployment",
            "restore_backup", "set_mode", "select_source",
            "install_project", "async_update_subentry",
            "GitHubClient",
        ):
            self.assertNotIn(forbidden, source)
        self.assertIn('project_key="lab_readonly_preview"', source)
        self.assertIn('runtime.deployment.prepare(', source)
        self.assertIn('runtime.deployment.confirm(', source)
        self.assertEqual(source.count('blocking_executor=hass.async_add_executor_job'), 2)
        self.assertIn('probatio.Required("confirm"): bool', source)
        self.assertIn('store["runtime"]', (LAB_ROOT / "__init__.py").read_text(encoding="utf-8"))

    def test_async_ws_handlers_are_scheduled_and_admin_guarded(self):
        sockets = (LAB_ROOT / "websocket_api.py").read_text(encoding="utf-8")
        self.assertEqual(sockets.count("@websocket_api.async_response"), 58)
        self.assertEqual(sockets.count("@websocket_api.require_admin"), 58)
        self.assertEqual(sockets.count("@websocket_api.websocket_command("), 58)
        self.assertIn("import probatio", sockets)
        self.assertNotIn("import voluptuous", sockets)
        for handler in ("async_state", "async_measure", "async_multicore",
                        "async_all", "async_get", "async_archive_repository_check",
                        "async_git_export", "async_git_retry", "async_download_json",
                        "async_projects_list", "async_projects_v1_preview",
                        "async_projects_import_v1", "async_projects_add",
                        "async_projects_retention", "async_projects_preselect",
                        "async_projects_source_preview", "async_git_read_configure",
                        "async_git_read_clear",
                        "async_settings_get", "async_settings_save",
                        "async_settings_ack_cpu_warning",
                        "async_batch_preview", "async_install_prepare",
                        "async_install_start", "async_install_status",
                         "async_deployment_restart"):
            self.assertIn(
                chr(10).join((
                    "@websocket_api.require_admin",
                    "@websocket_api.async_response",
                    "async def " + handler + "(",
                )),
                sockets,
            )

    def test_config_flow_uses_same_ha_schema_contract_as_v1(self):
        flow = (LAB_ROOT / "config_flow.py").read_text(encoding="utf-8")
        self.assertIn("import probatio", flow)
        self.assertIn("probatio.Schema({})", flow)
        self.assertNotIn("import voluptuous", flow)

    def test_idle_panel_has_no_recurring_timer(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        self.assertIn("if (this.isConnected && this._active())", frontend)
        self.assertNotIn("setInterval(", frontend)
        self.assertIn("this._observeCountdown(this._operation)", frontend)
        self.assertIn("this._syncCountdownTimer()", frontend)
        self.assertIn("id=\"remaining\"", frontend)
        self.assertIn("Math.max(1, (op.total_count === 87 ? 80 : 40) - step - elapsed)", frontend)
        self.assertIn("disconnectedCallback()", frontend)

    def test_responsive_diagnostics_are_grouped_without_duplicate_actions(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        self.assertIn('class="dashboard-grid"', frontend)
        self.assertIn('class="inner-panel status-panel"', frontend)
        self.assertIn('class="section-card export-card"', frontend)
        self.assertIn('class="diagnostic-results section-card"', frontend)
        self.assertIn("@media (min-width:1100px)", frontend)
        self.assertIn("@media (max-width:600px)", frontend)
        self.assertEqual(frontend.count('id="refresh"'), 1)
        self.assertEqual(frontend.count('id="git-export"'), 1)
        self.assertEqual(frontend.count('id="json-download"'), 1)
        self.assertLess(frontend.index("02 · Diagnoseexport"), frontend.index("04 · Auftragsverarbeitung"))
        self.assertLess(frontend.index("03 · Messergebnisse"), frontend.index("04 · Auftragsverarbeitung"))

    def test_source_check_has_visible_per_project_feedback_and_columns(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        self.assertIn('this._sourceRepository = repository;', frontend)
        self.assertIn('class="project-management-table"', frontend)
        self.assertIn('Prüfung läuft …', frontend)
        self.assertIn('Nicht verfügbar', frontend)
        self.assertIn('<th>Projekt</th><th>Git-Status</th><th>Einstellungen</th><th>Reihenfolge</th>', frontend)
        self.assertNotIn('class="preselect-toggle"', frontend)
        self.assertIn('class="batch-choice"', frontend)
        self.assertIn('@media (max-width:760px)', frontend)

    def test_batch_selection_uses_save_cancel_dialog(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        self.assertIn('id="batch-open"', frontend)
        self.assertIn('id="batch-dialog"', frontend)
        self.assertIn('id="batch-save"', frontend)
        self.assertIn('id="batch-cancel"', frontend)
        self.assertNotIn('id="batch-preview"', frontend)
        self.assertIn('this._batchDialogOpen = false', frontend)
        self.assertIn('projects/preselect', frontend)
        self.assertIn('batch_preselect === enabled', frontend)

    def test_backup_retention_dialog_is_separate_and_fail_closed(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        self.assertIn('id="backup-dialog-open"', frontend)
        self.assertIn('id="backup-dialog"', frontend)
        self.assertIn('class="backup-entry"', frontend)
        # 0.1.127: real backup list replaces the former disabled placeholder.
        self.assertNotIn('Erst nach Einführung echter V2-Sicherungen verfügbar', frontend)
        self.assertIn('class="backup-list-open"', frontend)
        self.assertIn('deploy_relay_v2_dev/backups/delete', frontend)
        self.assertIn('include_newest:view.includeNewest, confirm:true', frontend)
        self.assertIn('this._projectAction("retention"', frontend)
        self.assertIn('button.closest(".backup-entry")', frontend)
        self.assertIn('<th>Projekt</th><th>Git-Status</th><th>Einstellungen</th><th>Reihenfolge</th>', frontend)
        self.assertNotIn('<th>Sicherungen behalten</th>', frontend)

    def test_operation_settings_have_responsive_grid(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        self.assertIn('class="settings-fields"', frontend)
        self.assertIn('grid-template-columns:repeat(3,minmax(0,1fr))', frontend)
        self.assertIn('@media (max-width:850px)', frontend)
        for field in ('settings-mode', 'settings-readonly', 'settings-workers'):
            self.assertEqual(frontend.count('id="' + field + '"'), 1)

    def test_all_buttons_have_visible_press_and_focus_states(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        self.assertIn('button:not(:disabled):active', frontend)
        self.assertIn('button:not(:disabled):hover', frontend)
        self.assertIn('button:focus-visible', frontend)
        self.assertIn('prefers-reduced-motion:reduce', frontend)
        self.assertIn('id="settings-save"', frontend)
        self.assertNotIn('>Vorgaben speichern</button>', frontend)

    def test_diagnostics_sections_are_collapsible(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        self.assertIn('this._expandedSections = new Set()', frontend)
        self.assertEqual(frontend.count('class="section-toggle"'), 4)
        self.assertEqual(frontend.count('class="section-body"'), 4)
        self.assertIn('class="section-body" ', frontend)
        self.assertIn('this._expandedSections.has(id)', frontend)
        self.assertIn('<span>Import aus DRA-V1</span></button>', frontend)
        self.assertIn('id="project-import-all"', frontend)
        self.assertIn('class="import-choice"', frontend)
        self.assertIn('this._submitProjectImport()', frontend)

    def test_project_management_is_a_modal_outside_diagnostics(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        self.assertIn('this._projectDialogOpen = false;', frontend)
        self.assertIn('id="project-management-dialog" role="dialog" aria-modal="true"', frontend)
        self.assertIn('id="project-management-close"', frontend)
        self.assertIn('id="project-management-dismiss"', frontend)
        self.assertIn('id="project-management-title">Projektverwaltung', frontend)
        self.assertIn('this._openProjectDialog()', frontend)
        self.assertIn('id="project-add-open"', frontend)
        self.assertIn('id="backup-dialog-open"', frontend)
        self.assertNotIn('05 · Projektverwaltung', frontend)
        self.assertNotIn('<article class="section-card project-card">', frontend)
        self.assertNotIn('05 · Sammelaktualisierung', frontend)
        self.assertIn('id="project-batch-title">Sammelaktualisierung', frontend)
        self.assertLess(frontend.index('id="dra-settings-view"'),
                        frontend.index('id="project-management-dialog"'))
        self.assertLess(frontend.index('this._projectDialogOpen ?'),
                        frontend.index('id="project-management-dialog"'))

    def test_v1_inspired_dashboard_preserves_separate_diagnostics(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        self.assertIn('this._view = "main"', frontend)
        self.assertIn('id="dra-main-view"', frontend)
        self.assertIn('id="dra-settings-view"', frontend)
        self.assertIn('id="dra-toggle"', frontend)
        self.assertIn('id="dra-project-picker-open"', frontend)
        self.assertIn('id="dra-picker-dialog"', frontend)
        self.assertNotIn('id="dra-select"', frontend)
        self.assertNotIn('<h2>Geführter Ablauf</h2>', frontend)
        self.assertIn('<h2>Deployment</h2>', frontend)
        self.assertIn('Installation vorbereiten', frontend)
        self.assertIn('V1-Engine kann das Update vorbereiten', frontend)
        self.assertIn('Diagnose & Einstellungen', frontend)
        self.assertIn('@media(max-width:760px)', frontend)
        self.assertIn('id="dra-main-ref"', frontend)
        self.assertIn('this._mainSourceRef = ""', frontend)
        self.assertIn('this._sourceCheck({dataset:{repo:mainProject.repository}})', frontend)

    def test_single_deployment_button_and_animated_four_step_process(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        for item in (
            '<article class="dra-source-card">',
            '<h2>Quelle & Version</h2>',
            '<article class="dra-deployment-panel">',
            '<h2>Deployment</h2>',
            'id="dra-preview" class="dra-deploy-action stage-',
            '1/4 · Vorschau berechnen',
            '2/4 · Installation vorbereiten',
            'aria-label="Deployment-Fortschritt"',
            'dra-deploy-progress-fill',
            'dra-deploy-progress.running',
            '@keyframes dra-v1-loader-sweep',
            'dra-deploy-steps',
            'role="listitem"',
            '3 · ',
            'this._deploymentPreviewRef =',
            'this._sourcePreview?.sources_verified === true',
            'deploymentStage >= 3',
            'aria-live="polite"',
            'prefers-reduced-motion:reduce',
        ):
            self.assertIn(item,frontend)
        self.assertEqual(frontend.count('id="dra-preview"'),1)
        self.assertNotIn('id="dra-step1"',frontend)
        self.assertNotIn('id="dra-step2"',frontend)
        self.assertNotIn('<h2>Geführter Ablauf</h2>',frontend)
        self.assertNotIn('id="dra-source"',frontend)
        self.assertIn('installation_enabled === false',frontend)
        self.assertIn('aria-valuemax="4"',frontend)
        self.assertIn('stage-2:disabled {opacity:1;',frontend)

    def test_android_back_from_diagnostics_returns_to_dra_main(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        for part in (
            'this._viewHistoryKey = "dra-v2-"',
            'this._viewHistoryActive = false;',
            'window.addEventListener("popstate", this._boundHistoryPop)',
            'window.removeEventListener("popstate", this._boundHistoryPop)',
            '_onHistoryPop(event) {',
            '_navigateMainView(nextView) {',
            'window.history.pushState(state, "", window.location.href)',
            'window.history.back()',
            'state.dra_v2_dev_view = this._viewHistoryKey',
            'this._navigateMainView(this._view==="main"?"settings":"main")',
        ):
            self.assertIn(part, frontend)
        self.assertNotIn('this._view=this._view==="main"?"settings":"main";this._render()', frontend)

    def test_main_view_has_no_redundant_project_or_diagnostics_cards(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        main_start = frontend.index('id="dra-main-view"')
        settings_start = frontend.index('id="dra-settings-view"', main_start)
        main = frontend[main_start:settings_start]
        settings = frontend[settings_start:]
        self.assertIn('id="dra-project-manage"', main)
        self.assertNotIn('<h2>Geführter Ablauf</h2>', main)
        self.assertIn('<h2>Deployment</h2>', main)
        self.assertIn('Quelle & Version', main)
        self.assertIn('id="dra-main-ref"', main)
        self.assertIn('id="dra-preview"', main)
        self.assertNotIn('id="dra-settings-project"', frontend)
        self.assertNotIn('id="dra-open-diagnostics"', frontend)
        self.assertNotIn('<h2>Diagnose & Logs</h2>', main)
        self.assertNotIn('<p>Manifest: deploy-relay.json</p>', main)
        self.assertNotIn('Status: Registrierung vorhanden; Quelle noch nicht geprüft', main)
        self.assertNotIn('dra-main-grid', frontend)
        self.assertNotIn('Während eines laufenden Tests wird', main)
        self.assertIn('Während eines laufenden Tests wird', settings)
        self.assertEqual(frontend.count('Während eines laufenden Tests wird'), 1)
        self.assertIn('id="project-management-dialog"', frontend)

    def test_mobile_header_and_project_settings_actions_stay_on_one_row(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        self.assertIn('class="dialog-actions manage-dialog-actions', frontend)
        self.assertIn('grid-template-columns:minmax(0,1.5fr) repeat(2,minmax(0,1fr))', frontend)
        self.assertIn('.dra-actions #dra-refresh {grid-column:1;}', frontend)
        self.assertIn('.dra-actions #dra-toggle {grid-column:2;}', frontend)
        self.assertIn('.git-dialog .manage-dialog-actions button', frontend)
        self.assertIn('white-space:nowrap;', frontend)
        self.assertIn('@media (max-width:360px)', frontend)
        self.assertEqual(frontend.count('id="manage-remove-start"'), 1)
        self.assertEqual(frontend.count('id="manage-cancel"'), 1)
        self.assertEqual(frontend.count('id="manage-save"'), 1)

    def test_mobile_project_cards_are_compact_and_controls_share_a_row(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        self.assertIn('grid-template-areas:"number project project project" "status status settings order"', frontend)
        self.assertIn('grid-area:status;', frontend)
        self.assertIn('grid-area:settings;', frontend)
        self.assertIn('grid-area:order;', frontend)
        self.assertIn('.project-card td::before { content:none !important;', frontend)
        self.assertIn('.project-card td:nth-child(5) {', frontend)
        self.assertIn('.project-management-table .source-check.note', frontend)
        self.assertNotIn('content:"Git-Status"; display:block', frontend)

    def test_project_connection_is_separate_from_deployment_preview(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        server = (LAB_ROOT / "websocket_api.py").read_text(encoding="utf-8")
        self.assertIn('id="manage-connection-check"', frontend)
        self.assertIn('id="manage-access-mode"', frontend)
        self.assertIn('Verbindung erfolgreich', frontend)
        self.assertIn('Verbindung fehlgeschlagen', frontend)
        self.assertIn('project-management-table .source-check.unverified', frontend)
        self.assertIn('class="project-settings-open project-settings-open-style project-metal-button"', frontend)
        self.assertIn('class="project-icon"', frontend)
        self.assertIn('projects/connection_check', server)
        self.assertIn('inspect_repository_connection(', server)
        self.assertIn('async_projects_connection_check,', server)
        self.assertNotIn('this._sourceChecks.set(repository, false)', frontend)

    def test_new_project_connection_can_be_verified_without_prior_save(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        api = (LAB_ROOT / "websocket_api.py").read_text(encoding="utf-8")
        self.assertIn('this._checkDraftProjectConnection()', frontend)
        self.assertIn('async _checkDraftProjectConnection()', frontend)
        self.assertIn('async _saveNewProject()', frontend)
        self.assertIn('draft:true,...(token ? {token} : {})', frontend)
        self.assertIn('probatio.Optional("draft"): bool', api)
        self.assertIn('probatio.Optional("token"): str', api)
        self.assertIn('if not draft and not any(', api)
        self.assertIn('not GitReadAuth._valid_token(msg["token"])', api)
        self.assertIn('check_token = (msg.get("token") if draft', api)
        self.assertIn('token=check_token,', api)
        self.assertIn('@websocket_api.require_admin', api)
        self.assertIn('Ein neu eingegebener Token wird ausschließlich für diese Prüfung verwendet', frontend)
        self.assertNotIn('runtime.project_auth.save(repo, check_token)', api)
        self.assertNotIn('self._draftConnectionCheck = {repository,token', frontend)

    def test_project_management_uses_uniform_svg_icon_actions(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        self.assertIn('viewBox="0 0 24 24"', frontend)
        self.assertIn('xmlns="http://www.w3.org/2000/svg"', frontend)
        self.assertIn('stroke-width="1.9"', frontend)
        self.assertIn('const gearIcon = iconSvg(', frontend)
        self.assertIn('const upIcon = iconSvg(', frontend)
        self.assertIn('const downIcon = iconSvg(', frontend)
        self.assertIn('const plusIcon = iconSvg(', frontend)
        self.assertIn('const importIcon = iconSvg(', frontend)
        self.assertIn('const backupIcon = iconSvg(', frontend)
        self.assertIn('const closeIcon = iconSvg(', frontend)
        self.assertIn('title="Projekteinstellungen"', frontend)
        self.assertIn('title="Nach oben"', frontend)
        self.assertIn('title="Nach unten"', frontend)
        self.assertIn('aria-label="GitHub-Verbindung für', frontend)
        self.assertIn('class="project-action-primary"', frontend)
        self.assertIn('.project-management-dialog .project-management-table .source-check', frontend)
        self.assertIn('.project-management-dialog .project-actions .project-action-primary', frontend)
        self.assertIn('grid-template-columns:repeat(2,minmax(0,1fr))', frontend)
        self.assertNotIn('aria-label="Nach oben">↑', frontend)
        self.assertNotIn('aria-label="Nach unten">↓', frontend)

    def test_project_tiles_and_status_buttons_share_fixed_visual_contract(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        for term in (
            '"unverified";',
            'test.access_level === "RW" ? "RW" : "RO"',
            ': "?";',
            'class="project-row connection-',
            'recently-moved',
            'width:154px; max-width:100%; min-width:0; min-height:44px; height:44px;',
            'justify-content:center; align-items:center;',
            'class="project-status-label"',
            'project-moved-glow',
            'prefers-reduced-motion:reduce',
            'this._highlightMovedRepo = repo;',
            'this._scrollToMovedProject = true;',
            'movedRow?.scrollIntoView({block:"nearest", behavior:"smooth"})',
            'projectScroll.scrollTop = previousProjectScroll',
        ):
            self.assertIn(term, frontend)
        self.assertIn('connection-success', frontend)
        self.assertIn('connection-failure', frontend)
        self.assertNotIn('"Fehlgeschlagen" :', frontend)

    def test_all_project_connection_check_is_sequential_and_reports_progress(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        for marker in (
            'this._checkAllBusy = false;',
            'this._checkAllProgress = "";',
            'async _checkAllProjectConnections()',
            'const repositories = this._projects.map(p => p.repository)',
            'await this._checkProjectConnection(repository, true)',
            'this._checkAllBusy && !fromBulk',
            'Prüfung abgeschlossen:',
            'role="status" aria-live="polite"',
            'id="project-check-all"',
            'Alle Projekte prüfen',
            'this._checkAllProjectConnections()',
            '#project-check-all {grid-column:1 / -1;}',
        ):
            self.assertIn(marker, frontend)

    def test_metal_buttons_and_inactive_label_are_present(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        self.assertIn('const metalSvg = (svg, kind, index)', frontend)
        self.assertIn('dra-metal-', frontend)
        self.assertIn('stroke="url(#', frontend)
        self.assertIn('project-metal-button', frontend)
        self.assertIn('linear-gradient(143deg,#526d7e', frontend)
        self.assertIn('inset 0 1px 0 rgba(255,255,255,.57)', frontend)
        self.assertIn('project-metal-button::before', frontend)
        self.assertIn('project-metal-button::after', frontend)
        self.assertIn('project-metal-button:not(:disabled):active', frontend)
        self.assertIn('project-metal-button:disabled', frontend)
        self.assertIn('project-inactive-label', frontend)
        self.assertIn('aria-label="Projekt inaktiv">Inaktiv</span>', frontend)
        self.assertNotIn('Status: <strong>Inaktiv</strong>', frontend)
        self.assertIn('td.project-entry-inactive', frontend)
        self.assertIn('position:absolute; top:2px; right:8px', frontend)
        self.assertIn('position:relative; padding-right:76px', frontend)
        self.assertIn('white-space:nowrap; margin:0; padding:3px 7px', frontend)
        self.assertIn('font-weight:800; letter-spacing:.015em', frontend)
        self.assertIn('color:#ff8998', frontend)
        self.assertIn('prefers-reduced-motion:reduce', frontend)

    def test_access_mode_is_inline_to_saved_token_and_only_rendered_once(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        start = frontend.index('<div class="project-token-summary">')
        end = frontend.index('<div class="project-token-actions">', start)
        summary = frontend[start:end]
        self.assertIn('Gespeicherter Token:', summary)
        self.assertIn('class="safe"', summary)
        self.assertIn('Zugriffsart:', summary)
        self.assertIn('id="manage-access-mode"', summary)
        self.assertEqual(frontend.count('id="manage-access-mode"'), 1)
        self.assertIn('justify-content:space-between', frontend)
        self.assertIn('.project-token-access select.project-text', frontend)
        self.assertIn('this._saveProjectSettings()', frontend)
        self.assertIn('access_mode', frontend)

    def test_project_rows_selectable_independently_of_reorder_buttons(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        self.assertIn('_selectProjectRow(repo) {', frontend)
        self.assertIn('tabindex="0" aria-current=', frontend)
        self.assertIn('aria-label="Projekt ${this._escapeProject(p.name)} markieren"', frontend)
        self.assertIn('querySelectorAll(".project-row").forEach(row', frontend)
        self.assertIn('row.addEventListener("click", select)', frontend)
        self.assertIn('row.addEventListener("keydown"', frontend)
        self.assertIn('this._selectProjectRow(row.dataset.projectRepo)', frontend)
        self.assertIn('event.target?.closest?.("button, a, input, select, textarea, label")', frontend)
        self.assertIn('.project-row:focus-visible', frontend)
        self.assertIn('this._scrollToMovedProject = false', frontend)

    def test_project_management_scroll_content_stays_below_fixed_header(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        self.assertIn('id="project-management-scroll"', frontend)
        self.assertIn('class="project-management-scroll"', frontend)
        self.assertIn('.project-management-dialog {', frontend)
        self.assertIn('display:flex; flex-direction:column;', frontend)
        self.assertIn('overflow:hidden; max-height:92dvh;', frontend)
        self.assertIn('.project-management-dialog .project-management-scroll {', frontend)
        self.assertIn('min-height:0; flex:1 1 auto; overflow-y:auto; overflow-x:hidden;', frontend)
        self.assertIn('overscroll-behavior:contain;', frontend)
        self.assertIn('position:relative; top:auto; z-index:1; flex:0 0 auto;', frontend)
        self.assertNotIn('.project-management-dialog header { position:sticky;', frontend)
        opening = frontend.index('id="project-management-dialog"')
        header_end = frontend.index('</header>', opening)
        body_open = frontend.index('id="project-management-scroll"', header_end)
        first_paragraph = frontend.index('Reihenfolge: Anzeige, Standardprojekt', body_open)
        footer = frontend.index('id="project-management-dismiss"', first_paragraph)
        closing = re.search(r"</div>\s*</section>", frontend[footer:])
        self.assertIsNotNone(closing, "Scroll region must close before modal shell")
        self.assertLess(header_end, body_open)
        self.assertLess(body_open, first_paragraph)
        self.assertGreater(closing.start(), 0)
        self.assertIn('const previousProjectScroll = s.querySelector("#project-management-scroll")?.scrollTop ?? 0;', frontend)
        self.assertIn('const projectScroll = s.querySelector("#project-management-scroll");', frontend)
        self.assertIn('projectScroll.scrollTop = previousProjectScroll;', frontend)

    def test_native_project_select_replaced_by_custom_popup_and_batch_action(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        self.assertIn('this._projectPickerOpen = false;', frontend)
        self.assertIn('_openProjectPicker() {', frontend)
        self.assertIn('_chooseMainProject(repository) {', frontend)
        self.assertIn('_openPickerBatch() {', frontend)
        self.assertIn('id="dra-project-picker-open"', frontend)
        self.assertIn('id="dra-picker-dialog"', frontend)
        self.assertIn('role="dialog" aria-modal="true"', frontend)
        self.assertIn('id="dra-picker-close"', frontend)
        self.assertIn('class="dra-picker-entry', frontend)
        self.assertIn('data-repo=', frontend)
        self.assertIn('class="dra-picker-entry dra-picker-batch-entry', frontend)
        self.assertIn('id="dra-picker-batch"', frontend)
        self.assertIn('Sammelupdate', frontend)
        self.assertIn('Installation gesperrt', frontend)
        self.assertIn('this._mainBatchMode = true;', frontend)
        self.assertIn('_mainBatchProjects() {', frontend)
        self.assertIn('async _previewMainBatch() {', frontend)
        self.assertNotIn('id="dra-step1"', frontend)
        self.assertIn('id="dra-project-picker-open"', frontend)
        self.assertIn('this._openProjectPicker()', frontend)
        self.assertNotIn('id="dra-select"', frontend)
        self.assertIn('.dra-picker-entry.selected', frontend)
        self.assertIn('border-bottom:1px solid #43535f', frontend)
        self.assertIn('box-shadow:inset 0 1px 0 rgba(232,249,255,.28)', frontend)

    def test_batch_and_v2_system_settings_are_cards_in_project_management(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        settings = frontend.index('id="dra-settings-view"')
        diag_end = frontend.index('id="project-management-dialog"')
        batch = frontend.index('id="project-batch-title"')
        check_all = frontend.index('id="project-check-all"')
        v2card = frontend.index('class="project-v2-card"')
        footer = frontend.index('id="project-management-dismiss"')
        v2modal = frontend.index('id="project-v2-settings-dialog"')
        self.assertLess(check_all, batch)
        self.assertLess(batch, v2card)
        self.assertLess(v2card, footer)
        self.assertLess(footer, v2modal)
        self.assertIn('id="batch-open"', frontend)
        self.assertEqual(frontend.count('id="batch-open"'), 1)
        self.assertIn('id="project-v2-settings-open"', frontend)
        self.assertIn('id="project-v2-settings-close"', frontend)
        self.assertIn('id="project-v2-settings-dismiss"', frontend)
        self.assertIn('id="source-read-token"', frontend)
        self.assertIn('id="git-read-save"', frontend)
        self.assertIn('id="git-read-clear"', frontend)
        self.assertIn('id="source-ref"', frontend)
        self.assertNotIn('Backup-Richtlinie:', frontend)
        self.assertIn('id="v2-source-advanced"', frontend)
        self.assertEqual(frontend.count('id="source-read-token"'), 1)
        self.assertIn('_openV2Settings() {', frontend)
        self.assertIn('_closeV2Settings() {', frontend)
        self.assertIn('.project-v2-settings-scroll', frontend)
        self.assertIn('previousV2SettingsScroll', frontend)
        self.assertIn('pendingV2ReadToken', frontend)
        self.assertEqual(frontend.count('class="section-toggle"'), 4)

    def test_picker_batch_selects_preselected_group_not_editor(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        for term in (
            '_mainBatchProjects() {',
            '_batchEligibleProjects() {',
            'this._mainBatchMode = true;',
            'this._mainBatchMode = false;',
            'this._mainBatchPreview = null;',
            'async _previewMainBatch() {',
            'type:"deploy_relay_v2_dev/batch/preview"',
            'result.installation_enabled !== false',
            'result.sources_verified !== false',
            'dra-v2-dev-batch-preview.v1',
            'Sammelupdate · ${mainBatchProjects.length} von ${this._batchEligibleProjects().length} installierbaren Projekten',
            'id="dra-picker-batch"',
            'id="dra-preview"',
            'Die Quellstände sind noch nicht geprüft',
            'Eigenaktualisierung · zuletzt',
        ):
            self.assertIn(term, frontend)
        self.assertNotIn('this._openBatchDialog(); // Existing non-installing', frontend)

    def test_git_token_buttons_are_aligned_and_explanations_collapsed(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        self.assertIn('class="v2-token-buttons"', frontend)
        self.assertIn('grid-template-columns:repeat(2,minmax(0,1fr))', frontend)
        self.assertIn('id="git-read-save"', frontend)
        self.assertIn('id="git-read-clear"', frontend)
        self.assertIn('id="v2-source-advanced"', frontend)
        self.assertIn('Erweiterte Quellprüfung (optional)', frontend)
        self.assertNotIn('Backup-Richtlinie:', frontend)
        self.assertIn('V1-Sicherungen bleiben unangetastet', frontend)

    def test_synthetic_batch_picker_reorder_is_not_git_repo(self):
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        socket = (LAB_ROOT / "websocket_api.py").read_text(encoding="utf-8")
        catalog = (LAB_ROOT / "project_catalog.py").read_text(encoding="utf-8")
        for marker in (
            '_pickerEntries() {',
            '_movePickerEntry(repository,direction) {',
            'kind:"batch"',
            'repository === "__batch_picker__"',
            'action === "move_batch"',
            'class="project-row project-batch-picker-row',
            'class="dra-picker-entry dra-picker-batch-entry',
            'this._pickerBatchPosition = Number.isInteger(data.picker_batch_position)',
            'this._pickerBatchPosition = result.picker_batch_position',
        ):
            self.assertIn(marker,frontend)
        self.assertIn('elif action == "move_batch":',socket)
        self.assertIn('await runtime.projects.move_picker_batch',socket)
        self.assertIn('picker_batch_position',socket)
        self.assertIn('async def move_picker_batch(self, direction: int)',catalog)
        self.assertIn('picker_batch_position',catalog)
        self.assertIn('position = len(records)',catalog)
        self.assertNotIn('normalize_repo("__batch_picker__")',catalog)

    def test_config_flow_uses_test_domain_not_v1_domain(self):
        source = (LAB_ROOT / "config_flow.py").read_text(encoding="utf-8")
        self.assertIn("ConfigFlow, domain=DOMAIN", source)
        self.assertIn("self._abort_if_unique_id_configured()", source)
        self.assertNotIn("deploy_relay/panel", source)

    def test_readonly_trial_duration_is_40_seconds(self):
        """Longer synthetic-only HA restart window, no new write routes."""
        const = (LAB_ROOT / "const.py").read_text(encoding="utf-8")
        sockets = (LAB_ROOT / "websocket_api.py").read_text(encoding="utf-8")
        frontend = (LAB_ROOT / "frontend/lab.js").read_text(encoding="utf-8")
        self.assertNotIn("READONLY_TEST_STEPS", const)
        self.assertNotIn("deploy_relay_v2_dev/test/start", sockets)
        self.assertNotIn("async def async_start(", sockets)
        self.assertNotIn('id="start"', frontend)
        self.assertNotIn('querySelector("#start")', frontend)
        self.assertIn("CPU-/RAM-Messung", frontend)
        self.assertIn("Messlauf starten (40 s)", frontend)
        self.assertIn("Alle Tests nacheinander starten", frontend)
        self.assertIn("Mehrkern-Diagnose (1 / 2 / 4 / 6 / 8 / 10 / 12)", frontend)
        self.assertIn("No project or file access", (LAB_ROOT / "readonly_benchmark.py").read_text(encoding="utf-8"))
        self.assertNotIn("20-Sekunden-Test", frontend)
        self.assertNotIn("for index in range(1, 21):", sockets)
        self.assertEqual(sockets.count("@websocket_api.require_admin"), 58)


if __name__ == "__main__":
    unittest.main()
