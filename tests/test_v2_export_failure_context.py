"""0.1.128: diagnostic exports carry allowlisted install/batch failure context."""
from __future__ import annotations

from datetime import datetime, timezone
import importlib
import json
from pathlib import Path
import sys
import types
import unittest

try:
    import aiohttp  # noqa: F401
except ImportError:
    fake = types.ModuleType("aiohttp")
    fake.ClientSession = type("ClientSession", (), {})
    sys.modules["aiohttp"] = fake

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "deploy_relay_v2_dev"
PKG = "_v2_export_failure_context"
pkg = types.ModuleType(PKG)
pkg.__path__ = [str(ROOT)]
sys.modules[PKG] = pkg
diagnostics = importlib.import_module(PKG + ".source_diagnostics")
export = importlib.import_module(PKG + ".git_measurement_export")
bridge = importlib.import_module(PKG + ".v1_source_bridge")
gh = importlib.import_module(PKG + ".v1_engine.github_client")
inv = importlib.import_module(PKG + ".v1_engine.source_inventory")


class MockSettings:
    def snapshot(self):
        return {"mode": "sequential", "max_readonly_jobs": 2, "max_worker_processes": 4}

    def effective(self):
        return {"active_readonly_limit": 1, "mutation_limit": 0,
                "worker_budget_enforced": False}

    def core_status(self):
        return {"available_cores": 4}


def record():
    log = diagnostics.SourceDiagnosticLog()
    ctx = log.begin()
    log.bind_project(ctx, "TheDaimos/deploy-relay-agent-v2-dev")
    return log, log.finish(ctx, success=True, reason="none",
                           resources=diagnostics.resource_snapshot(MockSettings()))


def context(**batch_overrides):
    batch = {"status": "failed", "error_code": "source_invalid",
             "check_stage": "inventory", "error_detail": "inventory_transient_exhausted",
             "error_cause": "github_rate_limited",
             "project_key": "deploy_relay_agent_v2_dev", "current": 0, "total": 1}
    batch.update(batch_overrides)
    return {"schema": "dra-v2-deployment-context.v1", "batch": batch,
            "jobs": [{"operation_type": "install", "project_key": "gewitterradar",
                      "status": "failed", "phase": "inventory", "error_family": "source",
                      "created_at": "2026-12-18T09:40:00Z", "finished_at": None,
                      "restart_required": False}],
            "github_read": {"central_configured": False, "projects": [
                {"project_key": "deploy_relay_agent_v2_dev", "configured": False}]}}


class FailureContextExportTests(unittest.TestCase):
    def test_context_is_embedded_and_survives_pending_recheck(self):
        log, rec = record()
        now = datetime.now(timezone.utc)
        doc = export.archive_document(
            rec, version="0.1.128", now=now, export_id="d" * 32,
            private_source_repository=log.private_repository_for(rec["run_id"]),
            deployment_context=context())
        ctx = doc["snapshot"]["deployment_context"]
        self.assertEqual(ctx["batch"]["error_cause"], "github_rate_limited")
        self.assertEqual(ctx["batch"]["error_detail"], "inventory_transient_exhausted")
        self.assertFalse(ctx["github_read"]["projects"][0]["configured"])
        rebuilt, test_id = export._validated_snapshot(doc["snapshot"])
        self.assertEqual(rebuilt, doc["snapshot"])
        self.assertEqual(test_id, "V2-SOURCE-PREVIEW")
        raw = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"
        pending = {"path": export.archive_path(doc), "export_id": "d" * 32, "raw": raw,
                   "repository": "TheDaimos/Project-Log-And-Export"}
        self.assertEqual(export._validate_pending(pending), pending)
        self.assertLess(len(raw.encode()), export.MAX_EXPORT_BYTES)

    def test_without_context_document_is_unchanged(self):
        _log, rec = record()
        doc = export.archive_document(rec, version="0.1.128",
                                      now=datetime.now(timezone.utc), export_id="e" * 32)
        self.assertNotIn("deployment_context", doc["snapshot"])

    def test_unknown_or_free_text_values_are_rejected(self):
        _log, rec = record()
        now = datetime.now(timezone.utc)
        bad = [
            context(error_detail="github_pat_secret"),
            context(error_cause="HTTP 403: rate limit body"),
            context(project_key="/config/.storage"),
            context(status="weird"),
        ]
        extra = context()
        extra["batch"]["token"] = "x"
        bad.append(extra)
        job = context()
        job["jobs"][0]["phase"] = "../etc"
        bad.append(job)
        for value in bad:
            with self.assertRaises(export.GitMeasurementError):
                export.archive_document(rec, version="0.1.128", now=now,
                                        export_id="f" * 32, deployment_context=value)

    def test_idle_batch_is_allowed_as_null(self):
        _log, rec = record()
        value = context()
        value["batch"] = None
        doc = export.archive_document(rec, version="0.1.128",
                                      now=datetime.now(timezone.utc),
                                      export_id="a" * 32, deployment_context=value)
        self.assertIsNone(doc["snapshot"]["deployment_context"]["batch"])


class InventoryCauseTests(unittest.TestCase):
    def wrap(self, cause):
        try:
            raise inv.SourceInventoryError("cannot read managed source file 'x'") from cause
        except inv.SourceInventoryError as err:
            return err

    def test_causes_are_fixed_labels(self):
        cases = [
            (gh.GitHubRateLimitError("rate"), "github_rate_limited"),
            (gh.GitHubAccessError("403"), "github_forbidden"),
            (gh.GitHubAuthenticationError("401"), "github_authentication"),
            (gh.GitHubNotFoundError("404"), "github_not_found"),
            (gh.GitHubApiError("GitHub API returned HTTP 429"), "github_rate_limited"),
            (gh.GitHubApiError("GitHub API returned HTTP 503"), "github_server_error"),
            (TimeoutError(), "network_unavailable"),
            (ValueError("github_pat_x"), "unknown"),
        ]
        for cause, label in cases:
            self.assertEqual(bridge.inventory_failure_cause(self.wrap(cause)), label)
            self.assertIn(label, bridge.INVENTORY_CAUSES)

    def test_bridge_error_drops_unknown_cause_text(self):
        err = bridge.SourceBridgeError("inventory_transient_exhausted",
                                       check_stage="inventory", cause="free text")
        self.assertIsNone(err.cause)

    def test_batch_failure_exposes_transient_detail_and_cause(self):
        src = (ROOT / "batch_installation.py").read_text(encoding="utf-8")
        start = src.index('self._state["error_detail"] = (\n                    str(exc)')
        block = src[start:start + 900]
        self.assertIn('"inventory_transient_exhausted"', block)
        self.assertIn('self._state["error_cause"]', block)


if __name__ == "__main__":
    unittest.main()
