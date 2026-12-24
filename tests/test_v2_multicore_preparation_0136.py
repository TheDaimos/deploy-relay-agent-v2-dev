"""0.1.136: worker budget applied in controlled mode, verified blob cache, export of preparation metrics."""
from __future__ import annotations

import asyncio
import hashlib
import importlib
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    import aiohttp  # noqa: F401
except ImportError:
    fake = types.ModuleType("aiohttp")
    fake.ClientSession = type("ClientSession", (), {})
    sys.modules["aiohttp"] = fake

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "deploy_relay_v2_dev"
PKG = "_v2_multicore_0136_test"
pkg = types.ModuleType(PKG)
pkg.__path__ = [str(ROOT)]
sys.modules[PKG] = pkg
settings_mod = importlib.import_module(PKG + ".settings")
parallel = importlib.import_module(PKG + ".parallel_source_inventory")
gh = importlib.import_module(PKG + ".v1_engine.github_client")
manifest_mod = importlib.import_module(PKG + ".v1_engine.manifest")

REPO = "TheDaimos/synthetic"
SHA = "c" * 40
BASE = "custom_components/sample_component"
MANIFEST = {
    "schema": "deploy-relay.deployment.v1",
    "project": {"id": "sample_component", "name": "Sample"},
    "source": {"repository": REPO, "mode": "repository_contents"},
    "deployment": {"root": "/config", "groups": [{"id": "main", "source": BASE, "target": BASE, "mode": "replace_directory"}]},
    "lifecycle": {"after_install": "none"},
    "policy": {"allow_symlinks": False, "max_files": 3000, "max_uncompressed_bytes": 3145728},
}


def blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


def make_client(files, listed_override=None):
    downloads = []

    class Client:
        def __init__(self, session, token=None):
            pass

        async def async_list_directory(self, repository, path, *, ref):
            out = []
            for p, data in files.items():
                if p.startswith(path + "/") and "/" not in p[len(path) + 1:]:
                    sha = (listed_override or {}).get(p, blob_id(data))
                    out.append(gh.GitHubContentEntry(path=p, type="file", size=len(data), sha=sha))
            return tuple(out)

        async def async_iter_file_bytes(self, repository, path, *, ref, max_bytes):
            downloads.append(path)
            await asyncio.sleep(0)
            yield files[path]
    return Client, downloads


class Store:
    def __init__(self): self.value = None
    async def async_load(self): return self.value
    async def async_save(self, value): self.value = value


class WorkerBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_sequential_keeps_0135_behaviour(self):
        s = settings_mod.V2Settings(Store()); await s.load()
        self.assertEqual(s.parallelism(), {"io_concurrency": 8, "max_workers": 4})
        self.assertIs(s.effective()["worker_budget_enforced"], False)

    async def test_controlled_applies_configured_workers(self):
        s = settings_mod.V2Settings(Store()); await s.load()
        s._available_cores = 12
        await s.save({"mode": "controlled", "max_readonly_jobs": 2, "max_worker_processes": 8})
        self.assertEqual(s.parallelism(), {"io_concurrency": 16, "max_workers": 4})
        self.assertIs(s.effective()["worker_budget_enforced"], True)
        await s.save({"mode": "controlled", "max_readonly_jobs": 2, "max_worker_processes": 2})
        self.assertEqual(s.parallelism(), {"io_concurrency": 8, "max_workers": 2})


class BlobCacheTests(unittest.TestCase):
    def setUp(self):
        parallel.clear_blob_cache()
        self.manifest = manifest_mod.parse_manifest(MANIFEST, expected_repository=REPO)

    def build(self, client):
        async def run():
            inv = await parallel.async_build_source_inventory_parallel(None, self.manifest, source_ref="x", source_commit=SHA)
            self.stats = parallel.last_inventory_stats.get()
            return inv
        with patch.object(parallel, "GitHubClient", client):
            return asyncio.run(run())

    def test_second_version_downloads_only_changed_files(self):
        files = {f"{BASE}/f{i}.js": f"v1 {i}\n".encode() for i in range(30)}
        files[f"{BASE}/manifest.json"] = b'{"version":"1.0.0"}'
        c1, d1 = make_client(files)
        first = self.build(c1)
        self.assertEqual(len(d1), 31)
        files2 = dict(files); files2[f"{BASE}/f3.js"] = b"changed\n"; files2[f"{BASE}/manifest.json"] = b'{"version":"1.0.1"}'
        c2, d2 = make_client(files2)
        second = self.build(c2)
        self.assertEqual(sorted(d2), sorted([f"{BASE}/f3.js", f"{BASE}/manifest.json"]))  # only changed blobs
        stats = self.stats
        self.assertEqual((stats.downloaded, stats.from_cache), (2, 29))
        # identical result to a cold run
        parallel.clear_blob_cache(); c3, _ = make_client(files2)
        self.assertEqual(second, self.build(c3))
        self.assertNotEqual(first, second)

    def test_unverified_blob_id_is_never_cached(self):
        files = {f"{BASE}/a.js": b"real\n"}
        lie = {f"{BASE}/a.js": "0" * 40}
        c1, _ = make_client(files, lie)
        self.build(c1)
        c2, d2 = make_client(files, lie)
        self.build(c2)
        self.assertEqual(d2, [f"{BASE}/a.js"])


spec = importlib.util.spec_from_file_location(PKG + ".git_measurement_export", ROOT / "git_measurement_export.py")


class ExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.exp = importlib.import_module(PKG + ".git_measurement_export")
        except Exception as err:  # pragma: no cover - depends on HA test stubs
            raise unittest.SkipTest(f"export module needs HA stubs: {err}")

    def ctx(self, **extra):
        return {"schema": "dra-v2-deployment-context.v1", "batch": None, "jobs": [],
                "github_read": {"central_configured": False, "projects": []}, **extra}

    def test_without_measurements_unchanged(self):
        self.assertNotIn("preparations", self.exp.sanitized_deployment_context(self.ctx()))

    def test_preparations_and_resources_are_allowlisted(self):
        row = {"project_key": "ecowitt_ws90_weatherstation_pub", "outcome": "timeout", "reason_code": "timeout",
               "at": "2026-12-24T09:40:00Z", "configured_mode": "controlled", "duration_ms": 600000,
               "inventory_ms": None, "local_comparison_ms": None, "files": 384, "downloaded": 120,
               "from_cache": 0, "io_concurrency": 16, "max_workers": 4, "available_cores": 12}
        res = {"io_concurrency": 16, "max_workers": 4, "configured_mode": "controlled",
               "configured_worker_processes": 8, "available_cores": 12, "worker_budget_enforced": True}
        out = self.exp.sanitized_deployment_context(self.ctx(preparations=[row], resources=res))
        self.assertEqual(out["preparations"][0]["files"], 384)
        self.assertIs(out["resources"]["worker_budget_enforced"], True)
        for bad in ({**row, "reason_code": "/config/secret"}, {**row, "path": "x"}, {**row, "files": -1}):
            with self.assertRaises(self.exp.GitMeasurementError):
                self.exp.sanitized_deployment_context(self.ctx(preparations=[bad]))


if __name__ == "__main__":
    unittest.main()
