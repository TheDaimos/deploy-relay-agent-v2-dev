"""Strict V2 read-only manifest, source tree and difference plan contracts."""
from __future__ import annotations

import importlib
import json
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "deploy_relay_v2_dev"
PACKAGE = "_v2_source_preflight_test"
pkg = types.ModuleType(PACKAGE)
pkg.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = pkg
m = importlib.import_module(f"{PACKAGE}.source_preflight")

REPO = "TheDaimos/safe-repo"
SHA = "a" * 40


def manifest(groups=None, **changes):
    obj = {
        "schema": "deploy-relay.deployment.v1",
        "project": {"id": "safe_project", "name": "Safe Project"},
        "source": {"repository": REPO, "mode": "repository_contents"},
        "deployment": {
            "root": "/config",
            "groups": groups or [{"source": "custom_components/safe_project",
                                  "target": "custom_components/safe_project",
                                  "mode": "replace_directory"}],
        },
        "policy": {
            "allow_symlinks": False, "max_files": 100, "max_uncompressed_bytes": 4096,
        },
    }
    obj.update(changes)
    return json.dumps(obj).encode("utf-8")


def tree_item(path, content=b"x", *, mode="100644", kind="blob"):
    return {
        "path": path, "type": kind, "mode": mode,
        "size": len(content), "sha": m.git_blob_sha(content),
    }


class PurePreflightTests(unittest.TestCase):
    def test_parse_real_manifest_shape(self):
        obj = m.parse_manifest(manifest(), repository=REPO)
        self.assertEqual(obj["project_id"], "safe_project")
        self.assertEqual(obj["groups"][0]["target"], "custom_components/safe_project")

    def test_isolated_v2_test_target_only(self):
        accepted = m.parse_manifest(manifest(groups=[{
            "source": "payload", "target": "dra_v2_testprojekt",
            "mode": "replace_directory",
        }]), repository=REPO)
        self.assertEqual(accepted["groups"][0]["target"], "dra_v2_testprojekt")
        for denied in ("dra_v2_testprojekt/other", "dra_v2_testprojekt2",
                       ".storage", "secrets.yaml", "www/unapproved"):
            with self.subTest(target=denied), self.assertRaises(m.PreflightError):
                m.parse_manifest(manifest(groups=[{
                    "source": "payload", "target": denied,
                    "mode": "replace_directory",
                }]), repository=REPO)

    def test_rejects_untrusted_target_before_scanning(self):
        for target in ("custom_components/deploy_relay",
                       "custom_components/deploy_relay_v2_dev",
                       ".storage",
                       "secrets.yaml",
                       "www/something",
                       "custom_components/../evil",
                       "custom_components/safe_project/../evil",
                       r"custom_components\evil"):
            with self.subTest(target=target), self.assertRaises(m.PreflightError):
                m.parse_manifest(
                    manifest(groups=[{"source": "package", "target": target,
                                     "mode": "replace_directory"}]),
                    repository=REPO,
                )

    def test_wrong_owner_or_artifact_mode_never_approved(self):
        with self.assertRaises(m.PreflightError):
            m.parse_manifest(manifest(), repository="Another/safe-repo")
        obj = json.loads(manifest())
        obj["source"]["mode"] = "actions_artifact"
        with self.assertRaises(m.PreflightError):
            m.parse_manifest(json.dumps(obj).encode(), repository=REPO)

    def test_bounded_file_tree_and_diff(self):
        data = m.parse_manifest(manifest(), repository=REPO)
        prefix = "custom_components/safe_project/"
        files = m.inspect_tree(data, [
            tree_item(prefix + "old.py", b"new"),
            tree_item(prefix + "added.py", b"added"),
            {"path": "docs", "type": "tree", "mode": "040000"},
        ])
        local = {
            prefix + "old.py": m.git_blob_sha(b"old"),
            prefix + "retired.py": m.git_blob_sha(b"retired"),
        }
        report = m.compare_blobs(data, files, local, source_commit=SHA)
        self.assertEqual(report["add"], [prefix + "added.py"])
        self.assertEqual(report["change"], [prefix + "old.py"])
        self.assertEqual(report["remove"], [prefix + "retired.py"])
        self.assertEqual(report["unchanged_count"], 0)
        self.assertIs(report["installation_enabled"], False)
        self.assertIs(report["handover_required"], True)

    def test_symlinks_submodules_or_truncation_never_pass(self):
        data = m.parse_manifest(manifest(), repository=REPO)
        path = "custom_components/safe_project/p.py"
        for mode, kind in [("120000", "blob"), ("160000", "commit"),
                           ("100644", "tree")]:
            with self.subTest(mode=mode), self.assertRaises(m.PreflightError):
                m.inspect_tree(data, [tree_item(path, mode=mode, kind=kind)])
        with self.assertRaises(m.PreflightError):
            m.inspect_tree(data, [tree_item(path)] * 2)
        with self.assertRaises(m.PreflightError):
            m.inspect_tree(data, [])

    def test_no_implicit_treat_unknown_as_current(self):
        data = m.parse_manifest(manifest(), repository=REPO)
        for bad in (
            {"not/ours.py": SHA},
            {"custom_components/safe_project/one": "invalid"},
        ):
            with self.assertRaises(m.PreflightError):
                m.compare_blobs(data, [], bad, source_commit=SHA)
        with self.assertRaises(m.PreflightError):
            m.compare_blobs(data, [], {}, source_commit="main")

    def test_reject_excess_manifest_resource_policy_and_schema(self):
        for mutation in (
            lambda x: x["policy"].update({"max_files": 10000}),
            lambda x: x["policy"].update({"allow_symlinks": True}),
            lambda x: x.update({"schema": "unknown"}),
            lambda x: x["deployment"].update({"root": "/tmp"}),
        ):
            obj = json.loads(manifest())
            mutation(obj)
            with self.assertRaises(m.PreflightError):
                m.parse_manifest(json.dumps(obj).encode(), repository=REPO)

    def test_case_variant_target_roots_rejected_before_inventory(self):
        groups = [
            {"source": "package/one", "target": "custom_components/Target",
             "mode": "replace_directory"},
            {"source": "package/two", "target": "custom_components/target",
             "mode": "replace_directory"},
        ]
        with self.assertRaises(m.PreflightError):
            m.parse_manifest(manifest(groups=groups), repository=REPO)

    def test_v1_declared_budgets_are_accepted_but_not_trusted_as_v2_limits(self):
        obj = json.loads(manifest())
        obj["policy"]["max_files"] = 5000
        obj["policy"]["max_uncompressed_bytes"] = 150 * 1024 * 1024
        parsed = m.parse_manifest(json.dumps(obj).encode(), repository=REPO)
        self.assertEqual(parsed["max_files"], m.MAX_FILES)
        self.assertEqual(parsed["max_bytes"], m.MAX_BYTES)
        path = "custom_components/safe_project/"
        approved = m.inspect_tree(parsed, [tree_item(path + "one.py", b"ok")])
        self.assertEqual(len(approved), 1)
        # A remote source with a larger *actual* file is still fail-closed.
        too_large = tree_item(path + "large.bin", b"x")
        too_large["size"] = m.MAX_BYTES + 1
        with self.assertRaises(m.PreflightError):
            m.inspect_tree(parsed, [too_large])
        many = [tree_item(path + str(n) + ".py") for n in range(m.MAX_FILES + 1)]
        with self.assertRaises(m.PreflightError):
            m.inspect_tree(parsed, many)

    def test_verified_gewitterradar_sized_inventory_with_bounded_security_limits(self):
        """A 65-MB/279-file manifest scope must not fail the old 32-MB cap."""
        obj = json.loads(manifest())
        obj["policy"]["max_files"] = 5000
        obj["policy"]["max_uncompressed_bytes"] = 150 * 1024 * 1024
        parsed = m.parse_manifest(json.dumps(obj).encode(), repository=REPO)
        self.assertEqual(parsed["max_bytes"], 150 * 1024 * 1024)
        self.assertEqual(parsed["max_files"], m.MAX_FILES)

        prefix = "custom_components/safe_project/"
        # Synthetic Git metadata only: no oversized fixtures or real files.
        sizes = [64917942 // 279] * 279
        sizes[-1] += 64917942 - sum(sizes)
        entries = [
            {"path": f"{prefix}asset_{i:03d}.bin", "type": "blob",
             "mode": "100644", "size": size, "sha": SHA}
            for i, size in enumerate(sizes)
        ]
        accepted = m.inspect_tree(parsed, entries)
        self.assertEqual(len(accepted), 279)
        self.assertEqual(sum(item["size"] for item in accepted), 64917942)

        oversized = [dict(item) for item in entries]
        # Exceed the *total* source budget without an individually oversize blob.
        oversized[0]["size"] += 55 * 1024 * 1024
        oversized[1]["size"] += 55 * 1024 * 1024
        with self.assertRaisesRegex(m.PreflightError, "source exceeds manifest budget"):
            m.inspect_tree(parsed, oversized)

        smaller_manifest = json.loads(manifest())
        smaller_manifest["policy"]["max_uncompressed_bytes"] = 32 * 1024 * 1024
        smaller_manifest["policy"]["max_files"] = 500
        smaller = m.parse_manifest(json.dumps(smaller_manifest).encode(), repository=REPO)
        self.assertEqual(smaller["max_bytes"], 32 * 1024 * 1024)
        with self.assertRaisesRegex(m.PreflightError, "source exceeds manifest budget"):
            m.inspect_tree(smaller, entries)

    def test_declared_budgets_outside_v1_envelope_still_fail(self):
        for key, value in (
            ("max_files", m.MAX_DECLARED_FILES + 1),
            ("max_uncompressed_bytes", m.MAX_DECLARED_BYTES + 1),
            ("max_files", True),
            ("max_uncompressed_bytes", 0),
        ):
            obj = json.loads(manifest())
            obj["policy"][key] = value
            with self.subTest(key=key, value=value), self.assertRaises(m.PreflightError):
                m.parse_manifest(json.dumps(obj).encode(), repository=REPO)


    def test_large_repository_tree_counts_only_managed_install_files(self):
        """3,006 tree entries / 309 files in deployment scope must be accepted."""
        obj = json.loads(manifest())
        obj["policy"]["max_files"] = 5000
        obj["policy"]["max_uncompressed_bytes"] = 150 * 1024 * 1024
        parsed = m.parse_manifest(json.dumps(obj).encode(), repository=REPO)
        self.assertEqual(parsed["max_files"], 3000)
        prefix = "custom_components/safe_project/"
        entries = [
            {"path": f"{prefix}file_{i:04d}.bin", "type": "blob",
             "mode": "100644", "size": 1, "sha": SHA}
            for i in range(309)
        ]
        entries.extend(
            {"path": f"docs/unrelated_{i:05d}.txt", "type": "blob",
             "mode": "100644", "size": 1, "sha": SHA}
            for i in range(3006 - 309)
        )
        self.assertEqual(len(entries), 3006)
        self.assertEqual(len(m.inspect_tree(parsed, entries)), 309)
        with self.assertRaisesRegex(m.PreflightError, "repository tree incomplete or too large"):
            m.inspect_tree(parsed, entries + [\n                {"path": f"extra/file_{i:05d}.txt", "type": "blob",\n                 "mode": "100644", "size": 1, "sha": SHA}\n                for i in range(m.MAX_TREE - len(entries) + 1)\n            ])

    def test_new_3000_install_file_ceiling_remains_fail_closed(self):
        obj = json.loads(manifest())
        obj["policy"]["max_files"] = 5000
        obj["policy"]["max_uncompressed_bytes"] = 150 * 1024 * 1024
        parsed = m.parse_manifest(json.dumps(obj).encode(), repository=REPO)
        prefix = "custom_components/safe_project/"
        entries = [
            {"path": f"{prefix}{i:04d}.txt", "type": "blob",
             "mode": "100644", "size": 1, "sha": SHA}
            for i in range(3001)
        ]
        self.assertEqual(len(m.inspect_tree(parsed, entries[:3000])), 3000)
        with self.assertRaisesRegex(m.PreflightError, "source exceeds manifest budget"):
            m.inspect_tree(parsed, entries)

    def test_generated_git_blob_hash_has_canonical_format(self):
        self.assertEqual(m.git_blob_sha(b""), "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391")


if __name__ == "__main__":
    unittest.main()
