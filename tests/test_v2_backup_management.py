"""0.1.127 backup management: inventory, manual deletion, opt-in rotation.

Only temporary synthetic configuration folders are written.
"""
from __future__ import annotations

import asyncio
import importlib
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest

try:
    from aiohttp import ClientSession  # noqa: F401
except ImportError:
    fake = types.ModuleType("aiohttp")
    fake.ClientSession = type("ClientSession", (), {})
    sys.modules["aiohttp"] = fake

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "deploy_relay_v2_dev"
PKG = "_v2_backup_management_test"
pkg = types.ModuleType(PKG)
pkg.__path__ = [str(ROOT)]
sys.modules[PKG] = pkg
bm = importlib.import_module(PKG + ".backup_manager")
catalog = importlib.import_module(PKG + ".project_catalog")

SHA = "a" * 64


def make_backup(config: Path, project: str, ident: str, created: str,
                *, payload_bytes: int = 100, valid: bool = True) -> Path:
    folder = config / "deploy_relay_v2_dev" / "backups" / project / ident
    (folder / "files").mkdir(parents=True)
    (folder / "files" / "blob.bin").write_bytes(b"x" * payload_bytes)
    if valid:
        (folder / "backup.json").write_text(json.dumps({
            "schema": "deploy-relay.backup.v1", "transaction_id": ident,
            "project_id": project, "repository": "Owner/Repo",
            "created_at": created, "kind": "deployment",
            "source_ref": "deploy/dev", "source_commit": "b" * 40,
            "previous_version": "1.0.0", "target_version": "1.0.1",
            "version_marker": None, "snapshot_complete": True,
            "groups": [{"id": "g", "target": "custom_components/x",
                        "mode": "replace_directory", "files": []}],
            "entries": [{"target_path": "custom_components/x/a.py",
                         "operation": "change", "existed": True,
                         "sha256": SHA, "size": payload_bytes}],
        }), encoding="utf-8")
    return folder


class BackupInventoryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.config = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def seed(self, n=5, project="gewitterradar"):
        for i in range(n):
            make_backup(self.config, project, f"dra-{i:03}",
                        f"2026-12-{i + 1:02}T10:00:00Z", payload_bytes=1000 * (i + 1))

    def test_missing_area_is_empty_not_error(self):
        inv = bm.project_inventory(self.config, "gewitterradar")
        self.assertEqual((inv["count"], inv["orphan_count"], inv["disk_bytes"]), (0, 0, 0))
        self.assertEqual(bm.summary(self.config, ["gewitterradar"])["total_bytes"], 0)

    def test_inventory_counts_sizes_newest_and_orphans(self):
        self.seed(4)
        make_backup(self.config, "gewitterradar", "dra-broken", "", valid=False,
                    payload_bytes=777)
        inv = bm.project_inventory(self.config, "gewitterradar")
        self.assertEqual(inv["count"], 4)
        self.assertEqual(inv["orphan_count"], 1)
        self.assertEqual(inv["newest_id"], "dra-003")
        self.assertEqual([r["backup_id"] for r in inv["backups"]],
                         ["dra-003", "dra-002", "dra-001", "dra-000"])
        self.assertEqual(inv["orphans"][0]["backup_id"], "dra-broken")
        self.assertEqual(inv["orphans"][0]["disk_bytes"], 777)
        self.assertGreaterEqual(inv["disk_bytes"], 1000 + 2000 + 3000 + 4000 + 777)
        self.assertTrue(inv["backups"][0]["restore_capable"])

    def test_summary_reports_unassigned_folders(self):
        self.seed(2, "gewitterradar")
        self.seed(3, "legacy_project")
        result = bm.summary(self.config, ["gewitterradar", "weather_router"])
        self.assertEqual(result["projects"]["gewitterradar"]["count"], 2)
        self.assertEqual(result["projects"]["weather_router"]["count"], 0)
        self.assertEqual([u["project_folder"] for u in result["unassigned"]], ["legacy_project"])
        self.assertEqual(result["unassigned"][0]["count"], 3)

    def test_delete_selected_frees_space_and_keeps_rest(self):
        self.seed(5)
        result = bm.delete_backups(self.config, "gewitterradar", ["dra-000", "dra-001"])
        self.assertEqual(result["deleted"], ["dra-000", "dra-001"])
        self.assertGreaterEqual(result["freed_bytes"], 3000)
        inv = bm.project_inventory(self.config, "gewitterradar")
        self.assertEqual(inv["count"], 3)

    def test_newest_is_protected_unless_explicitly_included(self):
        self.seed(3)
        with self.assertRaisesRegex(bm.BackupManagerError, "Neueste"):
            bm.delete_backups(self.config, "gewitterradar", ["dra-000", "dra-002"])
        # All-or-nothing: the older one must still exist after the refusal.
        self.assertEqual(bm.project_inventory(self.config, "gewitterradar")["count"], 3)
        bm.delete_backups(self.config, "gewitterradar",
                          ["dra-000", "dra-001", "dra-002"], include_newest=True)
        self.assertEqual(bm.project_inventory(self.config, "gewitterradar")["count"], 0)

    def test_unknown_duplicate_and_traversal_ids_are_refused_before_any_delete(self):
        self.seed(3)
        for bad in (["dra-000", "nope"], ["dra-000", "dra-000"], ["../x"], ["a/b"], [], "dra-000"):
            with self.assertRaises(bm.BackupManagerError):
                bm.delete_backups(self.config, "gewitterradar", bad)
        self.assertEqual(bm.project_inventory(self.config, "gewitterradar")["count"], 3)
        for folder in ("../etc", "Gewitter", "", "a/b"):
            with self.assertRaises(bm.BackupManagerError):
                bm.project_inventory(self.config, folder)

    def test_running_transaction_cannot_be_deleted(self):
        self.seed(3)
        with self.assertRaisesRegex(bm.BackupManagerError, "laufenden Installation"):
            bm.delete_backups(self.config, "gewitterradar", ["dra-000"],
                              active_transactions=frozenset({"dra-000"}))

    def test_orphans_are_deletable_manually(self):
        self.seed(2)
        make_backup(self.config, "gewitterradar", "dra-broken", "", valid=False)
        bm.delete_backups(self.config, "gewitterradar", ["dra-broken"])
        self.assertEqual(bm.project_inventory(self.config, "gewitterradar")["orphan_count"], 0)

    def test_symlinked_backup_area_is_refused(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        (self.config / "deploy_relay_v2_dev").mkdir()
        (self.config / "deploy_relay_v2_dev" / "backups").symlink_to(outside.name)
        with self.assertRaises(bm.BackupManagerError):
            bm.summary(self.config, ["gewitterradar"])

    def test_rotation_keeps_newest_and_never_touches_orphans(self):
        self.seed(8)
        make_backup(self.config, "gewitterradar", "dra-broken", "", valid=False)
        removed = bm.rotate(self.config, "gewitterradar", 3)
        self.assertEqual(sorted(removed), [f"dra-{i:03}" for i in range(5)])
        inv = bm.project_inventory(self.config, "gewitterradar")
        self.assertEqual([r["backup_id"] for r in inv["backups"]],
                         ["dra-007", "dra-006", "dra-005"])
        self.assertEqual(inv["orphan_count"], 1)
        with self.assertRaises(bm.BackupManagerError):
            bm.rotate(self.config, "gewitterradar", 2)

    def test_rotation_respects_running_transaction(self):
        self.seed(5)
        removed = bm.rotate(self.config, "gewitterradar", 3,
                            active_transactions=frozenset({"dra-000"}))
        self.assertNotIn("dra-000", removed)


class MemoryStore:
    def __init__(self, value=None):
        self.value = value

    async def async_load(self):
        return self.value

    async def async_save(self, value):
        self.value = json.loads(json.dumps(value))


class AutoPruneCatalogTests(unittest.TestCase):
    def test_flag_defaults_off_persists_and_legacy_records_load(self):
        async def run():
            legacy = {"schema": catalog.SCHEMA, "projects": [{
                "project_id": "gewitterradar", "name": "Gewitterradar",
                "repository": "TheDaimos/gewitterradar", "manifest_path": "deploy-relay.json",
                "origin": "manual", "status": "pending_review", "backup_retention": 10,
                "batch_preselect": True}]}
            store = MemoryStore(legacy)
            cat = catalog.ProjectCatalog(store)
            await cat.load()
            self.assertIs(cat.list()[0]["auto_prune"], False)
            record = await cat.set_auto_prune("TheDaimos/gewitterradar", True)
            self.assertIs(record["auto_prune"], True)
            self.assertIs(store.value["projects"][0]["auto_prune"], True)
            again = catalog.ProjectCatalog(store)
            await again.load()
            self.assertIs(again.list()[0]["auto_prune"], True)
            with self.assertRaises(catalog.CatalogError):
                await cat.set_auto_prune("TheDaimos/gewitterradar", "yes")
            with self.assertRaises(catalog.CatalogError):
                await cat.set_auto_prune("TheDaimos/unknown", True)
        asyncio.run(run())


class WebSocketContractTests(unittest.TestCase):
    def test_delete_route_is_admin_confirmed_locked_and_running_aware(self):
        ws = (ROOT / "websocket_api.py").read_text(encoding="utf-8")
        start = ws.index('"deploy_relay_v2_dev/backups/delete"')
        block = ws[start:ws.index("@websocket_api.websocket_command(", start)]
        self.assertIn("@websocket_api.require_admin", block)
        self.assertIn('probatio.Required("confirm"): bool', block)
        self.assertIn('msg["confirm"] is not True', block)
        self.assertIn("runtime.backup_lock", block)
        self.assertIn("runtime.deployment.project_active(folder)", block)
        self.assertIn("async_add_executor_job", block)

    def test_rotation_hook_is_opt_in_and_success_only(self):
        init = (ROOT / "__init__.py").read_text(encoding="utf-8")
        self.assertIn('snapshot.get("status") != "success"', init)
        self.assertIn('project.get("auto_prune") is not True', init)
        self.assertIn("backup_manager.rotate", init)
        self.assertIn("async with backup_lock", init)


if __name__ == "__main__":
    unittest.main()


class RotationNowTests(unittest.TestCase):
    """0.1.133: apply retention on demand with a dry-run plan first."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.config = Path(self._tmp.name)
        for i in range(8):
            make_backup(self.config, "gewitterradar", f"dra-{i:03}",
                        f"2026-12-{i + 1:02}T10:00:00Z", payload_bytes=1000 * (i + 1))
        make_backup(self.config, "gewitterradar", "dra-broken", "", valid=False)

    def tearDown(self):
        self._tmp.cleanup()

    def test_plan_names_oldest_and_bytes_without_deleting(self):
        plan = bm.rotation_plan(self.config, "gewitterradar", 5)
        self.assertEqual(sorted(plan["remove_ids"]), ["dra-000", "dra-001", "dra-002"])
        self.assertEqual((plan["count"], plan["keep_count"], plan["orphan_count"]), (8, 5, 1))
        self.assertGreater(plan["remove_bytes"], 6000)
        self.assertEqual(bm.project_inventory(self.config, "gewitterradar")["count"], 8)

    def test_confirmed_rotation_deletes_plan_and_keeps_orphans(self):
        plan = bm.rotation_plan(self.config, "gewitterradar", 5)
        result = bm.rotate_confirmed(self.config, "gewitterradar", 5, plan["remove_ids"])
        self.assertEqual(sorted(result["removed"]), sorted(plan["remove_ids"]))
        self.assertEqual(result["freed_bytes"], plan["remove_bytes"])
        inv = bm.project_inventory(self.config, "gewitterradar")
        self.assertEqual((inv["count"], inv["orphan_count"]), (5, 1))

    def test_changed_inventory_refuses_and_deletes_nothing(self):
        plan = bm.rotation_plan(self.config, "gewitterradar", 5)
        with self.assertRaises(bm.BackupManagerError):
            bm.rotate_confirmed(self.config, "gewitterradar", 5, plan["remove_ids"][:2])
        self.assertEqual(bm.project_inventory(self.config, "gewitterradar")["count"], 8)

    def test_running_transaction_is_skipped_and_bounds_checked(self):
        plan = bm.rotation_plan(self.config, "gewitterradar", 5,
                                active_transactions=frozenset({"dra-000"}))
        self.assertNotIn("dra-000", plan["remove_ids"])
        self.assertEqual(len(plan["remove_ids"]), 3)
        for bad in (2, 101):
            with self.assertRaises(bm.BackupManagerError):
                bm.rotation_plan(self.config, "gewitterradar", bad)

    def test_nothing_to_do(self):
        plan = bm.rotation_plan(self.config, "gewitterradar", 10)
        self.assertEqual(plan["remove_ids"], [])
        self.assertEqual(bm.rotate_confirmed(self.config, "gewitterradar", 10, [])["removed"], [])
