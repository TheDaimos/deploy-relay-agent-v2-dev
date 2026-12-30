"""Remember the last deliberately chosen Git reference per project.

Comfort data only: it preselects a source in the panel and never authorizes a
preview or an installation. Unreadable stored data is ignored for this run and
is not overwritten.
"""
from __future__ import annotations

import asyncio
from typing import Protocol

SCHEMA = "dra-v2-source-refs.v1"
MAX_PROJECTS = 200
MAX_REF = 100
BATCH_MODES = ("recommended", "remembered")


class SourceRefError(ValueError):
    """The choice could not be stored."""


class RefStore(Protocol):
    async def async_load(self) -> object: ...
    async def async_save(self, value: dict[str, object]) -> None: ...


def _text(value: object) -> bool:
    return (type(value) is str and len(value) <= MAX_REF and value == value.strip()
            and value.isprintable())


class SourceRefMemory:
    def __init__(self, store: RefStore) -> None:
        self._store = store
        self._refs: dict[str, dict[str, str]] = {}
        self._writable = False
        self.batch_mode = "recommended"
        self._lock = asyncio.Lock()

    async def load(self) -> None:
        data = await self._store.async_load()
        if data is not None:
            refs = data.get("refs") if type(data) is dict else None
            if (type(refs) is not dict or data.get("schema") != SCHEMA or
                    len(refs) > MAX_PROJECTS or any(
                        type(key) is not str or type(row) is not dict or
                        set(row) != {"ref", "recommended"} or not row["ref"] or
                        not _text(row["ref"]) or not _text(row["recommended"])
                        for key, row in refs.items())):
                raise SourceRefError("invalid stored source references")
            self._refs = {key: dict(row) for key, row in refs.items()}
            mode = data.get("batch_mode", "recommended")
            self.batch_mode = mode if mode in BATCH_MODES else "recommended"
        self._writable = True

    def get(self, repository: str) -> dict[str, str] | None:
        row = self._refs.get(repository.casefold())
        return dict(row) if row else None

    async def remember(self, repository: str, ref: str, recommended: str = "") -> None:
        """Store a choice; an empty reference forgets the project."""
        if not _text(ref) or not _text(recommended):
            raise SourceRefError("invalid reference")
        async with self._lock:
            if not self._writable:
                raise SourceRefError("stored source references are unreadable")
            refs = dict(self._refs)
            key = repository.casefold()
            refs.pop(key, None)
            if ref:
                refs[key] = {"ref": ref, "recommended": recommended}
            while len(refs) > MAX_PROJECTS:
                refs.pop(next(iter(refs)))
            await self._save(refs, self.batch_mode)
            self._refs = refs

    async def set_batch_mode(self, mode: str) -> None:
        if mode not in BATCH_MODES:
            raise SourceRefError("invalid batch source mode")
        async with self._lock:
            if not self._writable:
                raise SourceRefError("stored source references are unreadable")
            await self._save(self._refs, mode)
            self.batch_mode = mode

    async def _save(self, refs: dict, mode: str) -> None:
        await self._store.async_save({"schema": SCHEMA, "refs": refs, "batch_mode": mode})


def batch_source(choices: dict, remembered: dict | None, mode: str) -> tuple[str, str | None, str]:
    """Pick (reference, commit, origin) for one project of a batch.

    A commit of None means the reference is not in the listed branches/tags but
    may still exist (long list or commit id) and has to be resolved live.
    """
    recommended = choices["recommended"]
    fallback = (recommended["ref"], recommended["commit"])
    if mode != "remembered":
        return (*fallback, "recommended")
    ref = remembered["ref"] if remembered else ""
    if not ref:
        return (*fallback, "not_remembered")
    for kind in ("branch", "tag"):
        for item in choices["choices"]:
            if item["kind"] == kind and item["ref"] == ref:
                return ref, item["commit"], "remembered"
    if choices["limited"] or (len(ref) == 40 and all(c in "0123456789abcdef" for c in ref)):
        return ref, None, "remembered"
    return (*fallback, "remembered_missing")
