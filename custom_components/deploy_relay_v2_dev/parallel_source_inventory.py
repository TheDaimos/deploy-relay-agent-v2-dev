"""DRA V2 0.1.135 – parallel source inventory for install preparation.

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
from hashlib import sha256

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


async def async_build_source_inventory_parallel(
    session: ClientSession,
    manifest: DeploymentManifest,
    *,
    source_ref: str,
    source_commit: str,
    token: str | None = None,
) -> SourceInventory:
    """Same result as V1 async_build_source_inventory, reading up to 8 files at once."""
    if manifest.source_mode != "repository_contents":
        raise SourceInventoryError(
            "V0.13 source inventory supports repository_contents only"
        )

    plan: DeploymentPlan = build_plan(
        manifest,
        source_ref=source_ref,
        source_commit=source_commit,
    )
    client = GitHubClient(session, token)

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
            digest = sha256()
            actual_size = 0
            marker_bytes = (
                bytearray()
                if should_scan_version_markers(relative_path, advertised_size)
                else None
            )
            try:
                async for chunk in client.async_iter_file_bytes(
                    plan.repository,
                    source_path,
                    ref=plan.source_commit,
                    max_bytes=file_budget,
                ):
                    digest.update(chunk)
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
            return relative_path, source_path, actual_size, digest.hexdigest(), marker_bytes

        semaphore = asyncio.Semaphore(INVENTORY_CONCURRENCY)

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
            if marker_bytes is not None:
                version_markers.extend(
                    extract_version_markers(
                        group.id,
                        relative_path,
                        bytes(marker_bytes),
                    )
                )

        groups.append(
            SourceGroupInventory(
                group_id=group.id,
                files=tuple(sorted(files, key=lambda item: item.relative_path)),
            )
        )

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
