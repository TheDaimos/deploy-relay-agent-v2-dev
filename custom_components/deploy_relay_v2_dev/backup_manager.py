"""DRA V2 backup inventory, manual deletion and optional rotation.

Only the V2-owned backup area ``<config>/deploy_relay_v2_dev/backups`` is
read or changed. V1 data folders are never touched. All functions are
blocking filesystem code and must run in an executor, never in the HA event
loop. Path resolution reuses the reviewed V1-engine helpers so no new path
policy is invented.

Safety rules:
* Deletion only for backup folders that exist in the inventory of exactly
  one project folder; unknown, malformed or duplicate identifiers reject
  the whole request before anything is deleted.
* The newest valid backup of a project is protected unless the operator
  explicitly includes it.
* Backups of a currently running V1 transaction are never deleted.
* Automatic rotation only removes complete, readable backups (never
  orphaned folders) and only when the project has opted in.
"""
from __future__ import annotations

from datetime import UTC, datetime
import os
from pathlib import Path
import re
import shutil
from typing import Any

from .v1_engine import deployment as engine
from .v1_engine.const import DEPLOY_DATA_DIR

SUMMARY_SCHEMA = "dra-v2-backup-summary.v1"
LIST_SCHEMA = "dra-v2-backup-list.v1"
DELETE_SCHEMA = "dra-v2-backup-delete.v1"
ROTATION_SCHEMA = "dra-v2-backup-rotation.v1"
MAX_DELETE = 200
MAX_FOLDERS = 512
_FOLDER = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_BACKUP_ID = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


class BackupManagerError(ValueError):
    """Safe, user-presentable backup management failure."""


def _tree_bytes(path: Path) -> int:
    """Real on-disk payload size of a directory; symlinks are not followed."""
    total = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _iso_mtime(path: Path) -> str:
    try:
        stamp = path.stat().st_mtime
    except OSError:
        return ""
    return datetime.fromtimestamp(stamp, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def backups_root(config_root: Path) -> Path | None:
    """Return the V2 backup root or None; refuse symlinked/escaping paths."""
    root = config_root.resolve()
    current = root
    for part in (DEPLOY_DATA_DIR, "backups"):
        current = current / part
        if not current.exists():
            return None
        if current.is_symlink() or not current.is_dir():
            raise BackupManagerError("Sicherungsbereich unsicher")
    if root not in current.resolve().parents:
        raise BackupManagerError("Sicherungsbereich außerhalb der Konfiguration")
    return current


def _project_dir(config_root: Path, folder: str) -> Path | None:
    if type(folder) is not str or not _FOLDER.fullmatch(folder):
        raise BackupManagerError("Ungültiger Sicherungsordner")
    try:
        return engine._backup_project_root(config_root, folder, create=False)
    except engine.DeploymentError:
        raise BackupManagerError("Sicherungsordner unsicher") from None


def project_inventory(config_root: Path, folder: str) -> dict[str, Any]:
    """Valid backups (newest first) plus unreadable/orphaned folders."""
    parent = _project_dir(config_root, folder)
    result: dict[str, Any] = {
        "schema": LIST_SCHEMA, "project_folder": folder,
        "backups": [], "orphans": [], "count": 0, "orphan_count": 0,
        "disk_bytes": 0, "newest_id": None,
    }
    if parent is None:
        return result
    try:
        valid = engine.list_project_backups(config_root, folder)
    except engine.DeploymentError:
        raise BackupManagerError("Sicherungen nicht lesbar") from None
    valid_ids = {str(item["transaction_id"]) for item in valid}
    rows = []
    for item in valid:
        ident = str(item["transaction_id"])
        rows.append({
            "backup_id": ident,
            "created_at": item.get("created_at") or "",
            "kind": item.get("kind"),
            "source_ref": item.get("source_ref"),
            "source_commit": item.get("source_commit"),
            "previous_version": item.get("previous_version"),
            "target_version": item.get("target_version"),
            "restore_capable": bool(item.get("restore_capable")),
            "files": int(item.get("stored_files") or 0),
            "disk_bytes": _tree_bytes(parent / ident),
        })
    orphans = []
    children = 0
    for child in sorted(parent.iterdir(), key=lambda p: p.name):
        children += 1
        if children > MAX_FOLDERS:
            raise BackupManagerError("Zu viele Sicherungsordner")
        if child.is_symlink() or not child.is_dir() or child.name in valid_ids:
            continue
        if not _BACKUP_ID.fullmatch(child.name):
            continue
        orphans.append({
            "backup_id": child.name,
            "modified_at": _iso_mtime(child),
            "disk_bytes": _tree_bytes(child),
        })
    result.update({
        "backups": rows, "orphans": orphans, "count": len(rows),
        "orphan_count": len(orphans), "disk_bytes": _tree_bytes(parent),
        "newest_id": rows[0]["backup_id"] if rows else None,
    })
    return result


def summary(config_root: Path, folders: list[str]) -> dict[str, Any]:
    """Counts and real sizes per catalog folder plus unassigned folders."""
    projects: dict[str, dict[str, Any]] = {}
    for folder in folders:
        inv = project_inventory(config_root, folder)
        projects[folder] = {
            "count": inv["count"], "orphan_count": inv["orphan_count"],
            "disk_bytes": inv["disk_bytes"],
        }
    unassigned = []
    root = backups_root(config_root)
    total = 0
    if root is not None:
        total = _tree_bytes(root)
        known = set(folders)
        for child in sorted(root.iterdir(), key=lambda p: p.name)[:MAX_FOLDERS]:
            if (child.is_symlink() or not child.is_dir() or child.name in known
                    or not _FOLDER.fullmatch(child.name)):
                continue
            inv = project_inventory(config_root, child.name)
            unassigned.append({
                "project_folder": child.name, "count": inv["count"],
                "orphan_count": inv["orphan_count"], "disk_bytes": inv["disk_bytes"],
            })
    return {"schema": SUMMARY_SCHEMA, "projects": projects,
            "unassigned": unassigned, "total_bytes": total}


def delete_backups(
    config_root: Path, folder: str, backup_ids: object, *,
    include_newest: bool = False,
    active_transactions: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Delete exactly the requested backups or nothing at all."""
    if (type(backup_ids) is not list or not backup_ids
            or len(backup_ids) > MAX_DELETE):
        raise BackupManagerError("Ungültige Auswahl")
    if any(type(x) is not str or not _BACKUP_ID.fullmatch(x) for x in backup_ids):
        raise BackupManagerError("Ungültige Sicherungskennung")
    if len(set(backup_ids)) != len(backup_ids):
        raise BackupManagerError("Sicherung doppelt ausgewählt")
    inv = project_inventory(config_root, folder)
    known = ({row["backup_id"] for row in inv["backups"]}
             | {row["backup_id"] for row in inv["orphans"]})
    if any(ident not in known for ident in backup_ids):
        raise BackupManagerError("Sicherung nicht gefunden – Liste neu laden")
    if any(ident in active_transactions for ident in backup_ids):
        raise BackupManagerError("Sicherung gehört zu einer laufenden Installation")
    if inv["newest_id"] in backup_ids and not include_newest:
        raise BackupManagerError("Neueste Sicherung ist geschützt")
    deleted: list[str] = []
    freed = 0
    for ident in backup_ids:
        try:
            path = engine._backup_root_by_id(config_root, folder, ident)
        except (engine.DeploymentError, LookupError):
            raise BackupManagerError("Sicherung nicht gefunden – Liste neu laden") from None
        size = _tree_bytes(path)
        shutil.rmtree(path)
        deleted.append(ident)
        freed += size
    return {"schema": DELETE_SCHEMA, "project_folder": folder,
            "deleted": deleted, "freed_bytes": freed}


def rotate(config_root: Path, folder: str, retain: int, *,
           active_transactions: frozenset[str] = frozenset()) -> list[str]:
    """Opt-in rotation: keep the newest ``retain`` valid backups.

    Orphaned folders are never removed automatically.
    """
    if type(retain) is not int or not 3 <= retain <= 100:
        raise BackupManagerError("Ungültige Aufbewahrungszahl")
    if _project_dir(config_root, folder) is None:
        return []
    try:
        return engine.prune_project_backups(
            config_root, folder, retain, protected_ids=set(active_transactions))
    except (engine.DeploymentError, LookupError, OSError):
        raise BackupManagerError("Aufräumen fehlgeschlagen") from None


def rotation_plan(config_root: Path, folder: str, retain: int, *,
                  active_transactions: frozenset[str] = frozenset()) -> dict[str, Any]:
    """Dry run of :func:`rotate`: which valid backups would go and how much space.

    Mirrors ``engine.prune_project_backups``: oldest first, running
    transactions skipped, orphans untouched.
    """
    if type(retain) is not int or not 3 <= retain <= 100:
        raise BackupManagerError("Ungültige Aufbewahrungszahl")
    inventory = project_inventory(config_root, folder)
    rows = inventory["backups"]
    remove_count = max(0, len(rows) - retain)
    remove = []
    for row in reversed(rows):
        if len(remove) >= remove_count:
            break
        if row["backup_id"] in active_transactions:
            continue
        remove.append(row)
    return {
        "schema": ROTATION_SCHEMA, "project_folder": folder, "retain": retain,
        "count": len(rows), "orphan_count": inventory["orphan_count"],
        "remove_ids": [row["backup_id"] for row in remove],
        "remove_bytes": sum(int(row["disk_bytes"]) for row in remove),
        "keep_count": len(rows) - len(remove),
    }


def rotate_confirmed(config_root: Path, folder: str, retain: int, expected_ids: list[str], *,
                     active_transactions: frozenset[str] = frozenset()) -> dict[str, Any]:
    """Run the rotation only if it still matches the plan the operator confirmed."""
    plan = rotation_plan(config_root, folder, retain, active_transactions=active_transactions)
    if sorted(plan["remove_ids"]) != sorted(str(i) for i in expected_ids):
        raise BackupManagerError("Bestand hat sich geändert – Liste neu laden")
    if not plan["remove_ids"]:
        return {**plan, "removed": [], "freed_bytes": 0}
    removed = rotate(config_root, folder, retain, active_transactions=active_transactions)
    return {**plan, "removed": removed,
            "freed_bytes": plan["remove_bytes"] if sorted(removed) == sorted(plan["remove_ids"]) else None}
