"""Freeze a Git source and prepare the proven V1 deployment input for V2.

This is a backend-only adapter: no writing, browser authorization or WebSocket
route. Uses the V1 manifest, source inventory and local target comparison.
All remote source bytes are read from the exact pinned commit, not a branch.
"""
from __future__ import annotations

from dataclasses import dataclass
import asyncio
from pathlib import Path
import re
from typing import Any

from .v1_engine.github_client import (
    GitHubAccessError, GitHubApiError, GitHubAuthenticationError, GitHubClient,
    GitHubNotFoundError, GitHubRateLimitError,
)
from .v1_engine.manifest import DeploymentManifest, parse_manifest
from .v1_engine.preview import PreviewResult
from .parallel_preview import MAX_WORKERS as PREVIEW_MAX_WORKERS, async_build_parallel_preview
from .v1_engine.repository import normalize_repository
from .v1_engine.source_inventory import SourceInventory, SourceInventoryError
# 0.1.135: same inventory as the V1 engine, but up to 8 files read at once (V1 engine stays unchanged).
from .parallel_source_inventory import async_build_source_inventory_parallel as async_build_source_inventory
from .parallel_source_inventory import inventory_concurrency, last_inventory_stats
from contextvars import ContextVar
from time import monotonic

# 0.1.136: measured preparation metrics of the current task (no paths, no contents).
last_prepare_metrics: ContextVar[dict | None] = ContextVar("dra_v2_prepare_metrics", default=None)

COMMIT = re.compile(r"[0-9a-f]{40}\Z")
PROJECT = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
MAX_MANIFEST_BYTES = 262144


# Fixed safe inventory failure labels: no paths, GitHub bodies or credentials.
INVENTORY_SAFE_ERRORS = {
    "source exceeds manifest max_files": "inventory_file_limit",
    "source exceeds manifest max_uncompressed_bytes": "inventory_byte_limit",
    "source contains duplicate normalized paths": "inventory_duplicate_paths",
    "duplicate/cyclic source directory discovery": "inventory_directory_cycle",
    "unsafe source path returned by GitHub": "inventory_unsafe_path",
}


# Restrict retries to transient GitHub transport/rate failures. Do not retry
# malformed manifests, unsafe paths, byte limits, authentication, or SHA drift.
_MAX_INVENTORY_ATTEMPTS = 3
_INVENTORY_RETRY_DELAYS = (2, 5)


# Allowlisted cause labels for diagnostics: no paths, bodies or credentials.
INVENTORY_CAUSES = frozenset({
    "github_rate_limited", "github_forbidden", "github_authentication",
    "github_not_found", "github_server_error", "network_unavailable", "unknown",
})


def inventory_failure_cause(error: BaseException | None) -> str:
    """Map the underlying GitHub/network failure to a fixed safe label."""
    cause = getattr(error, "__cause__", None)
    if isinstance(cause, GitHubRateLimitError):
        return "github_rate_limited"
    if isinstance(cause, GitHubAccessError):
        return "github_forbidden"
    if isinstance(cause, GitHubAuthenticationError):
        return "github_authentication"
    if isinstance(cause, GitHubNotFoundError):
        return "github_not_found"
    if isinstance(cause, GitHubApiError):
        if str(cause) == "GitHub API returned HTTP 429":
            return "github_rate_limited"
        if str(cause).startswith("GitHub API returned HTTP 5"):
            return "github_server_error"
        return "unknown"
    if isinstance(cause, (ConnectionError, TimeoutError, OSError)):
        return "network_unavailable"
    return "unknown"


def _transient_inventory_failure(error: SourceInventoryError) -> bool:
    cause = error.__cause__
    if isinstance(cause, (GitHubRateLimitError, GitHubAccessError)):
        # GitHub secondary rate limits may report HTTP 403 while the primary
        # X-RateLimit-Remaining counter is nonzero. A permanent 403 still fails
        # closed after at most three read-only attempts.
        return True
    if isinstance(cause, GitHubApiError):
        return str(cause) in {
            "GitHub API returned HTTP 429",
            "GitHub API returned HTTP 500",
            "GitHub API returned HTTP 502",
            "GitHub API returned HTTP 503",
            "GitHub API returned HTTP 504",
        }
    # Network disconnections during a single pinned, read-only file request
    # are transient. Avoid exposing raw network exception text in HA status.
    return isinstance(cause, (ConnectionError, TimeoutError, OSError))


async def _build_verified_inventory_with_retry(
    session: Any, manifest: DeploymentManifest, *, source_ref: str,
    source_commit: str, token: str | None,
) -> SourceInventory:
    for attempt in range(_MAX_INVENTORY_ATTEMPTS):
        try:
            return await async_build_source_inventory(
                session, manifest, source_ref=source_ref,
                source_commit=source_commit, token=token)
        except SourceInventoryError as exc:
            if not _transient_inventory_failure(exc):
                raise
            if attempt + 1 == _MAX_INVENTORY_ATTEMPTS:
                raise SourceBridgeError(
                    "inventory_transient_exhausted", check_stage="inventory",
                    cause=inventory_failure_cause(exc)) from None
            await asyncio.sleep(_INVENTORY_RETRY_DELAYS[attempt])
    raise SourceBridgeError("inventory_transient_exhausted",
                            check_stage="inventory")


class SourceBridgeError(ValueError):
    """Safe stage-labelled failure; never includes tokens or remote payloads."""

    def __init__(self, message: str, *, check_stage: str = "source_reference",
                 cause: str | None = None) -> None:
        super().__init__(message)
        self.check_stage = check_stage
        self.cause = cause if cause in INVENTORY_CAUSES else None


@dataclass(frozen=True, slots=True)
class PreparedV1Source:
    manifest: DeploymentManifest
    inventory: SourceInventory
    preview: PreviewResult


async def prepare_frozen_v1_source(
    *, session: Any, repository: str, source_ref: str,
    source_commit: str, expected_project_id: str,
    config_root: Path, token: str | None = None,
    manifest_path: str = "deploy-relay.json",
    io_concurrency: int | None = None, max_workers: int | None = None,
) -> PreparedV1Source:
    """Build immutable V1 objects for one server-chosen registered project.

    This must be called only by a trusted backend with a server-registered
    repository and fixed commit. It never writes any project or backup data.
    """
    if (type(repository) is not str or not repository or
        type(source_ref) is not str or not 1 <= len(source_ref) <= 255 or
        type(source_commit) is not str or not COMMIT.fullmatch(source_commit) or
        type(expected_project_id) is not str or not PROJECT.fullmatch(expected_project_id) or
        not isinstance(config_root, Path) or config_root.is_symlink() or
        type(manifest_path) is not str or manifest_path != "deploy-relay.json" or
        token is not None and type(token) is not str):
        raise SourceBridgeError("invalid source identity")
    try:
        normalized = normalize_repository(repository)
    except (ValueError, TypeError):
        raise SourceBridgeError("invalid source repository") from None
    if normalized.casefold() != repository.casefold():
        raise SourceBridgeError("unexpected repository spelling")
    client = GitHubClient(session, token)
    # Prove that the supplied SHA is a real, immutable commit in this repo.
    try:
        resolved = await client.async_resolve_commit(normalized, source_commit)
    except Exception:
        raise SourceBridgeError("source commit not verifiable") from None
    if resolved != source_commit:
        raise SourceBridgeError("source moved unexpectedly")
    try:
        raw = await client.async_get_file_bytes(
            normalized, manifest_path, ref=source_commit,
            max_bytes=MAX_MANIFEST_BYTES,
        )
        manifest = parse_manifest(raw, expected_repository=normalized,
                                  expected_project_id=expected_project_id)
    except Exception:
        raise SourceBridgeError("verified manifest unavailable or invalid",
                                check_stage="manifest") from None
    # The caller may pass a dict through the context (shared across task copies).
    if max_workers is not None:
        # Independent-group processes stay bounded by the tested parallel preview limit.
        max_workers = max(1, min(int(max_workers), PREVIEW_MAX_WORKERS))
    metrics = last_prepare_metrics.get()
    if metrics is None:
        metrics = {}
        last_prepare_metrics.set(metrics)
    metrics.update(inventory_ms=None, local_comparison_ms=None, files=None,
                   downloaded=None, from_cache=None,
                   io_concurrency=io_concurrency or 8, max_workers=max_workers or 4)
    if io_concurrency is not None:
        inventory_concurrency.set(io_concurrency)
    started = monotonic()
    try:
        inventory = await _build_verified_inventory_with_retry(
            session, manifest, source_ref=source_ref,
            source_commit=source_commit, token=token)
    except SourceInventoryError as exc:
        mapped = INVENTORY_SAFE_ERRORS.get(str(exc))
        raise SourceBridgeError(
            mapped or "inventory_read_unavailable",
            check_stage="inventory",
            cause=None if mapped else inventory_failure_cause(exc)) from None
    except SourceBridgeError:
        raise
    except Exception:
        raise SourceBridgeError("inventory_read_unavailable",
                                check_stage="inventory") from None
    metrics["inventory_ms"] = int((monotonic() - started) * 1000)
    stats = last_inventory_stats.get()
    if stats is not None:
        metrics.update(files=stats.files, downloaded=stats.downloaded,
                       from_cache=stats.from_cache, io_concurrency=stats.concurrency)
    started = monotonic()
    try:
        preview = await async_build_parallel_preview(
            manifest, inventory, config_root=config_root,
            **({"max_workers": max_workers} if max_workers else {}),
        )
    except Exception:
        raise SourceBridgeError("local comparison not safely possible",
                                check_stage="local_comparison") from None
    if (preview.source_commit != source_commit or
        preview.project_id != expected_project_id or
        inventory.repository.casefold() != normalized.casefold()):
        raise SourceBridgeError("source preview identity mismatch",
                                check_stage="local_comparison")
    metrics["local_comparison_ms"] = int((monotonic() - started) * 1000)
    return PreparedV1Source(manifest,inventory,preview)
