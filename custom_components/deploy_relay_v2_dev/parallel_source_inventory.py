"""DRA V2 0.1.135/0.1.136 – parallel source inventory for install preparation.

The reused V1 engine (v1_engine/source_inventory.py) stays byte-identical to the
public V1 source. This V2 module produces the very same SourceInventory from the
same frozen commit, using the engine's own planner, file discovery, GitHub
client, size limits and version-marker scan – it only reads up to
INVENTORY_CONCURRENCY files at the same time instead of strictly one by one.
Every file is still fully downloaded, hashed and size-checked; limits are
reserved before any download starts.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import sha1, sha256

from aiohttp import ClientSession

from .v1_engine.github_client import GitHubApiError, GitHubClient, GitHubNotFoundError
from .v1_engine.manifest import DeploymentManifest
from .v1_engine.planner import DeploymentPlan, build_plan
from .v1_engine.source_inventory import (
    SourceGroupInventory,
    SourceInventory,
    SourceInventoryError,
    SourceInventoryFile,
    _group_file_specs,
)
from .v1_engine.version_markers import (
    MAX_VERSION_MARKER_SCAN_BYTES,
    VersionMarker,
    extract_version_markers,
    should_scan_version_markers,
)

INVENTORY_CONCURRENCY = 8
MAX_INVENTORY_CONCURRENCY = 16
# Set by the trusted backend from the administrator's worker budget (settings.parallelism()).
inventory_concurrency: ContextVar[int] = ContextVar("dra_v2_inventory_concurrency", default=INVENTORY_CONCURRENCY)

# 0.1.136 – verified blob cache (memory only, this HA run). A file is taken from
# the cache only if GitHub lists the *same git blob id and size* for it in the
# exact commit, and that blob id was proven earlier by downloading the bytes and
# recomputing git's own blob hash. No file contents are stored, only
# (blob id, size) -> sha256 and the version markers V1 extracted from it.
_BLOB_CACHE: "OrderedDict[tuple[str, str, int], tuple[str, dict | None]]" = OrderedDict()
BLOB_CACHE_MAX = 50000


@dataclass
class InventoryStats:
    files: int = 0
    downloaded: int = 0
    from_cache: int = 0
    concurrency: int = INVENTORY_CONCURRENCY
    extra: dict = field(default_factory=dict)


last_inventory_stats: ContextVar[InventoryStats | None] = ContextVar("dra_v2_inventory_stats", default=None)


def _git_blob_id(size: int) -> "sha1":
    h = sha1()
    h.update(b"blob " + str(size).encode() + b"\0")
    return h


def clear_blob_cache() -> None:
    _BLOB_CACHE.clear()


class _RecordingClient:
    """GitHubClient proxy that remembers the blob id GitHub lists per path."""

    def __init__(self, client):
        self._client = client
        self.blob_ids: dict[str, tuple[str, int]] = {}

    async def async_list_directory(self, repository, path, *, ref):
        entries = await self._client.async_list_directory(repository, path, ref=ref)
        for entry in entries:
            if getattr(entry, "type", None) == "file" and isinstance(getattr(entry, "sha", None), str):
                self.blob_ids[entry.path] = (entry.sha.lower(), entry.size)
        return entries

    def __getattr__(self, name):
        return getattr(self._client, name)



async def async_build_source_inventory_parallel(
    session: ClientSession,
    manifest: DeploymentManifest,
    *,
    source_ref: str,
    source_commit: str,
    token: str | None = None,
) -> SourceInventory:
    """Same result as V1 async_build_source_inventory: parallel reads, verified blob cache."""
    if manifest.source_mode != "repository_contents":
        raise SourceInventoryError(
            "V0.13 source inventory supports repository_contents only"
        )

    plan: DeploymentPlan = build_plan(
        manifest,
        source_ref=source_ref,
        source_commit=source_commit,
    )
    client = _RecordingClient(GitHubClient(session, token))
    concurrency = inventory_concurrency.get()
    if type(concurrency) is not int or not 1 <= concurrency <= MAX_INVENTORY_CONCURRENCY:
        concurrency = INVENTORY_CONCURRENCY
    stats = InventoryStats(concurrency=concurrency)
    last_inventory_stats.set(stats)
    repo_key = plan.repository.casefold()

    groups: list[SourceGroupInventory] = []
    version_markers: list[VersionMarker] = []
    total_files = 0
    total_bytes = 0

    for group in plan.groups:
        specs = await _group_file_specs(
            client,
            group,
            repository=plan.repository,
            commit_sha=plan.source_commit,
            max_files=manifest.max_files - total_files,
        )

        files: list[SourceInventoryFile] = []
        # DRA V2 0.1.135: up to INVENTORY_CONCURRENCY files of one frozen commit
        # are read at the same time. Every file is still fully read, hashed and
        # size-checked; limits are reserved before any download starts, so the
        # result is identical to the former strictly sequential reading.
        known: list[tuple[str, str, int]] = []
        unknown: list[tuple[str, str, None]] = []
        reserved = total_bytes
        for relative_path, source_path, advertised_size in specs:
            total_files += 1
            if total_files > manifest.max_files:
                raise SourceInventoryError("source exceeds manifest max_files")
            if advertised_size is None:
                unknown.append((relative_path, source_path, None))
                continue
            if reserved + advertised_size > manifest.max_uncompressed_bytes:
                raise SourceInventoryError(
                    "source exceeds manifest max_uncompressed_bytes"
                )
            reserved += advertised_size
            known.append((relative_path, source_path, advertised_size))
        del specs

        async def read_file(relative_path: str, source_path: str,
                            advertised_size: int | None, file_budget: int):
            scan = should_scan_version_markers(relative_path, advertised_size)
            listed = client.blob_ids.get(source_path)
            key = (repo_key, listed[0], listed[1]) if listed and listed[1] == advertised_size else None
            if key is not None and key in _BLOB_CACHE:
                hexdigest, markers = _BLOB_CACHE[key]
                marker_key = (group.id, relative_path)
                if not scan or (markers is not None and marker_key in markers):
                    _BLOB_CACHE.move_to_end(key)
                    stats.from_cache += 1
                    return (relative_path, source_path, advertised_size, hexdigest,
                            markers[marker_key] if scan else None)
            digest = sha256()
            blob = _git_blob_id(advertised_size) if key is not None else None
            actual_size = 0
            marker_bytes = bytearray() if scan else None
            try:
                async for chunk in client.async_iter_file_bytes(
                    plan.repository,
                    source_path,
                    ref=plan.source_commit,
                    max_bytes=file_budget,
                ):
                    digest.update(chunk)
                    if blob is not None:
                        blob.update(chunk)
                    actual_size += len(chunk)
                    if marker_bytes is not None:
                        if actual_size <= MAX_VERSION_MARKER_SCAN_BYTES:
                            marker_bytes.extend(chunk)
                        else:
                            marker_bytes = None
            except (GitHubNotFoundError, GitHubApiError) as err:
                raise SourceInventoryError(
                    f"cannot read managed source file {source_path!r}"
                ) from err
            if advertised_size is not None and actual_size != advertised_size:
                raise SourceInventoryError(
                    f"GitHub file size changed while reading {source_path!r}"
                )
            stats.downloaded += 1
            hexdigest = digest.hexdigest()
            found = None
            if marker_bytes is not None:
                found = tuple(extract_version_markers(group.id, relative_path, bytes(marker_bytes)))
            if blob is not None and actual_size == advertised_size and blob.hexdigest() == key[1]:
                previous = _BLOB_CACHE.get(key)
                markers = dict(previous[1]) if previous and previous[1] is not None else {}
                if found is not None:
                    markers[(group.id, relative_path)] = found
                _BLOB_CACHE[key] = (hexdigest, markers if markers else (None if found is None else markers))
                _BLOB_CACHE.move_to_end(key)
                while len(_BLOB_CACHE) > BLOB_CACHE_MAX:
                    _BLOB_CACHE.popitem(last=False)
            return relative_path, source_path, actual_size, hexdigest, found

        semaphore = asyncio.Semaphore(concurrency)

        async def bounded(spec):
            async with semaphore:
                return await read_file(*spec, spec[2])

        results = []
        tasks = [asyncio.ensure_future(bounded(spec)) for spec in known]
        try:
            for task in tasks:
                results.append(await task)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        known_bytes = sum(item[2] for item in results)
        if total_bytes + known_bytes > manifest.max_uncompressed_bytes:
            raise SourceInventoryError(
                "source exceeds manifest max_uncompressed_bytes"
            )
        total_bytes += known_bytes
        # Files without an advertised size keep the former sequential budget.
        for relative_path, source_path, _ in unknown:
            remaining = manifest.max_uncompressed_bytes - total_bytes
            item = await read_file(relative_path, source_path, None, remaining)
            total_bytes += item[2]
            if total_bytes > manifest.max_uncompressed_bytes:
                raise SourceInventoryError(
                    "source exceeds manifest max_uncompressed_bytes"
                )
            results.append(item)

        for relative_path, source_path, actual_size, digest_hex, marker_bytes in results:
            files.append(
                SourceInventoryFile(
                    relative_path=relative_path,
                    source_path=source_path,
                    size=actual_size,
                    sha256=digest_hex,
                )
            )
            if marker_bytes is not None:  # already extracted markers (tuple) or None
                version_markers.extend(marker_bytes)

        groups.append(
            SourceGroupInventory(
                group_id=group.id,
                files=tuple(sorted(files, key=lambda item: item.relative_path)),
            )
        )

    stats.files = total_files
    return SourceInventory(
        project_id=plan.project_id,
        repository=plan.repository,
        source_ref=plan.source_ref,
        source_commit=plan.source_commit,
        groups=tuple(groups),
        total_files=total_files,
        total_bytes=total_bytes,
        version_markers=tuple(
            sorted(
                version_markers,
                key=lambda item: (
                    -item.rank,
                    item.group_id,
                    item.relative_path,
                    item.name,
                ),
            )
        ),
    )
