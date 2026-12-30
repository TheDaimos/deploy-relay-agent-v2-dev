"""0.2.1: the chosen Git reference per project survives a restart."""
import asyncio
import importlib.util
import pathlib
import unittest

PATH = pathlib.Path(__file__).parents[1] / "custom_components/deploy_relay_v2_dev/source_ref_memory.py"
SPEC = importlib.util.spec_from_file_location("source_ref_memory", PATH)
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


class Store:
    def __init__(self, data=None):
        self.data = data

    async def async_load(self):
        return self.data

    async def async_save(self, value):
        self.data = value


class SourceRefMemoryTests(unittest.TestCase):
    def test_survives_restart_per_project_and_forgets(self):
        async def run():
            store = Store()
            first = module.SourceRefMemory(store)
            await first.load()
            await first.remember("Owner/WSP", "WSP-3.9.xx", "WSP-3.9.xx")
            await first.remember("Owner/GR", "main")
            second = module.SourceRefMemory(store)
            await second.load()
            self.assertEqual(second.get("owner/wsp")["ref"], "WSP-3.9.xx")
            self.assertEqual(second.get("Owner/GR")["ref"], "main")
            await second.remember("Owner/WSP", "")
            self.assertIsNone(second.get("Owner/WSP"))
        asyncio.run(run())

    def test_unreadable_data_is_not_overwritten(self):
        async def run():
            store = Store({"schema": "other"})
            memory = module.SourceRefMemory(store)
            with self.assertRaises(module.SourceRefError):
                await memory.load()
            with self.assertRaises(module.SourceRefError):
                await memory.remember("Owner/WSP", "main")
            self.assertEqual(store.data, {"schema": "other"})
        asyncio.run(run())

    def test_rejects_unsafe_reference(self):
        async def run():
            memory = module.SourceRefMemory(Store())
            await memory.load()
            for ref in ("x" * 101, "a\nb", " main"):
                with self.assertRaises(module.SourceRefError):
                    await memory.remember("Owner/WSP", ref)
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
