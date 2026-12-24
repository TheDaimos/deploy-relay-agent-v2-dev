"""0.1.135: parallel install-preparation inventory equals the unchanged V1 engine result."""
from __future__ import annotations

import asyncio
import importlib
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

try:
    import aiohttp  # noqa: F401
except ImportError:
    fake = types.ModuleType("aiohttp")
    fake.ClientSession = type("ClientSession", (), {})
    sys.modules["aiohttp"] = fake

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "deploy_relay_v2_dev"
PKG = "_v2_parallel_inventory_test"
package = types.ModuleType(PKG)
package.__path__ = [str(ROOT)]
sys.modules[PKG] = package
parallel = importlib.import_module(PKG + ".parallel_source_inventory")
v1 = importlib.import_module(PKG + ".v1_engine.source_inventory")
gh = importlib.import_module(PKG + ".v1_engine.github_client")
manifest_mod = importlib.import_module(PKG + ".v1_engine.manifest")

SHA = "b" * 40
REPO = "TheDaimos/synthetic"
MANIFEST = {
    "schema": "deploy-relay.deployment.v1",
    "project": {"id": "sample_component", "name": "Sample"},
    "source": {"repository": REPO, "mode": "repository_contents"},
    "deployment": {"root": "/config", "groups": [{"id": "main", "source": "custom_components/sample_component",
                                                    "target": "custom_components/sample_component", "mode": "replace_directory"}]},
    "lifecycle": {"after_install": "none"},
    "policy": {"allow_symlinks": False, "max_files": 3000, "max_uncompressed_bytes": 3145728},
}
BASE = "custom_components/sample_component"
FILES = {f"{BASE}/f{i:03d}.js": (f"// file {i}\n" * (i % 7 + 1)).encode() for i in range(60)}
FILES[f"{BASE}/manifest.json"] = b'{"version": "1.2.3"}'
FILES[f"{BASE}/sub/a.py"] = b'VERSION = "1.2.3"\n'


class FakeClient:
    active = 0
    peak = 0

    def __init__(self, session, token=None):
        pass

    async def async_list_directory(self, repository, path, *, ref):
        entries, dirs = [], set()
        for p, data in FILES.items():
            rest = p[len(path) + 1:] if p.startswith(path + "/") else None
            if rest is None:
                continue
            if "/" in rest:
                dirs.add(path + "/" + rest.split("/")[0])
            else:
                entries.append(gh.GitHubContentEntry(path=p, type="file", size=len(data), sha="x"))
        entries += [gh.GitHubContentEntry(path=d, type="dir", size=0, sha="x") for d in sorted(dirs)]
        return tuple(entries)

    async def async_iter_file_bytes(self, repository, path, *, ref, max_bytes):
        FakeClient.active += 1
        FakeClient.peak = max(FakeClient.peak, FakeClient.active)
        try:
            await asyncio.sleep(0.002)
            data = FILES[path]
            for i in range(0, len(data), 16):
                yield data[i:i + 16]
        finally:
            FakeClient.active -= 1


class ParallelInventoryTests(unittest.TestCase):
    def setUp(self):
        self.manifest = manifest_mod.parse_manifest(MANIFEST, expected_repository=REPO)

    def run_both(self):
        with patch.object(v1, "GitHubClient", FakeClient), patch.object(parallel, "GitHubClient", FakeClient):
            FakeClient.peak = 0
            seq = asyncio.run(v1.async_build_source_inventory(None, self.manifest, source_ref="develop", source_commit=SHA))
            seq_peak = FakeClient.peak
            FakeClient.peak = 0
            par = asyncio.run(parallel.async_build_source_inventory_parallel(None, self.manifest, source_ref="develop", source_commit=SHA))
            return seq, seq_peak, par, FakeClient.peak

    def test_same_result_as_unchanged_v1_engine(self):
        seq, seq_peak, par, par_peak = self.run_both()
        self.assertEqual(seq, par)
        self.assertEqual(seq_peak, 1)
        self.assertEqual(par_peak, parallel.INVENTORY_CONCURRENCY)
        self.assertEqual(parallel.INVENTORY_CONCURRENCY, 8)

    def test_limits_checked_before_any_download(self):
        small = manifest_mod.parse_manifest({**MANIFEST, "policy": {**MANIFEST["policy"], "max_uncompressed_bytes": 200}}, expected_repository=REPO)
        with patch.object(parallel, "GitHubClient", FakeClient):
            FakeClient.peak = 0
            with self.assertRaisesRegex(v1.SourceInventoryError, "max_uncompressed_bytes"):
                asyncio.run(parallel.async_build_source_inventory_parallel(None, small, source_ref="develop", source_commit=SHA))
            self.assertEqual(FakeClient.peak, 0)

    def test_read_error_cancels_remaining_downloads(self):
        class Broken(FakeClient):
            async def async_iter_file_bytes(self, repository, path, *, ref, max_bytes):
                if path.endswith("f010.js"):
                    raise gh.GitHubApiError("boom")
                async for chunk in FakeClient.async_iter_file_bytes(self, repository, path, ref=ref, max_bytes=max_bytes):
                    yield chunk
        with patch.object(parallel, "GitHubClient", Broken):
            with self.assertRaisesRegex(v1.SourceInventoryError, "cannot read managed source file"):
                asyncio.run(parallel.async_build_source_inventory_parallel(None, self.manifest, source_ref="develop", source_commit=SHA))
        self.assertEqual(FakeClient.active, 0)


if __name__ == "__main__":
    unittest.main()
