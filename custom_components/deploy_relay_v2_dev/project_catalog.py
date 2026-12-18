"""V2-only project catalog: opt-in V1 metadata import, no V1 writes/secrets."""
from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from typing import Protocol

SCHEMA = "dra-v2-dev-projects.v1"
DEFAULT_RETENTION = 10
MIN_RETENTION = 3
MAX_RETENTION = 100
MAX_PROJECTS = 32
_NAME = re.compile(r"^[^\x00-\x1f\x7f<>]{1,80}\Z")
_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}\Z")
_PROJECT_ID = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
# Repository identities with independently verified deploy-relay.json project IDs.
# Other repositories keep their generated proposal ID and are still checked
# against their signed/pinned source manifest before installation.
_KNOWN_PROJECT_IDS = {
    "thedaimos/deploy-relay-agent-dev": "deploy_relay",
    "thedaimos/weather-router-dev": "weather_router",
    "thedaimos/weather-router-extensions-dev": "weather_router_private_extensions",
}

_MANIFEST = "deploy-relay.json"
_ENTRY_KEYS = frozenset({
    "project_id", "name", "repository", "manifest_path",
    "origin", "status", "backup_retention", "batch_preselect",
})
_LEGACY_ENTRY_KEYS = _ENTRY_KEYS - {"batch_preselect"}
_EXTENDED_KEYS = _ENTRY_KEYS | {"active", "note", "access_mode", "auto_prune"}


class CatalogError(ValueError):
    """Safe catalog error without credentials."""


class CatalogStore(Protocol):
    async def async_load(self) -> object: ...
    async def async_save(self, value: dict[str, object]) -> None: ...


def normalize_repo(repository: object) -> str:
    if type(repository) is not str:
        raise CatalogError("invalid repository")
    value = repository.strip()
    if value.startswith("https://github.com/"):
        value = value[len("https://github.com/"):]
    if value.endswith(".git"):
        value = value[:-4]
    if not _REPOSITORY.fullmatch(value):
        raise CatalogError("invalid repository")
    owner, name = value.split("/", 1)
    if owner in (".", "..") or name in (".", ".."):
        raise CatalogError("invalid repository")
    return value


def sanitize_entry(row: object) -> dict[str, object]:
    if type(row) is not dict or not (_LEGACY_ENTRY_KEYS <= set(row) <= _EXTENDED_KEYS or _ENTRY_KEYS <= set(row) <= _EXTENDED_KEYS):
        raise CatalogError("invalid project record")
    repo = normalize_repo(row["repository"])
    if type(row["project_id"]) is not str or not _PROJECT_ID.fullmatch(row["project_id"]):
        raise CatalogError("invalid project identity")
    name = row["name"]
    if type(name) is not str or not _NAME.fullmatch(name) or name.strip() != name:
        raise CatalogError("invalid project label")
    if row["manifest_path"] != _MANIFEST:
        raise CatalogError("unsupported manifest")
    if row["origin"] not in ("v1_import", "manual") or type(row["origin"]) is not str:
        raise CatalogError("invalid project origin")
    if row["status"] != "pending_review":
        raise CatalogError("invalid project status")
    retention = row["backup_retention"]
    if type(retention) is not int or not MIN_RETENTION <= retention <= MAX_RETENTION:
        raise CatalogError("invalid backup retention")
    preselect = row.get("batch_preselect", True)
    if type(preselect) is not bool:
        raise CatalogError("invalid batch preselection")
    active = row.get("active", True)
    note = row.get("note", "")
    if type(active) is not bool or type(note) is not str or len(note) > 500 or any(ord(c) < 32 and c not in (chr(10), chr(9)) for c in note):
        raise CatalogError("invalid project settings")
    auto_prune = row.get("auto_prune", False)
    if type(auto_prune) is not bool:
        raise CatalogError("invalid automatic rotation flag")
    access_mode = row.get("access_mode", "read_only")
    if access_mode not in ("read_only", "read_write") or type(access_mode) is not str:
        raise CatalogError("invalid declared access mode")
    return {
        "active": active, "note": note, "access_mode": access_mode,
        "project_id": row["project_id"], "name": name, "repository": repo,
        "manifest_path": _MANIFEST, "origin": row["origin"],
        "status": "pending_review", "backup_retention": retention,
        "batch_preselect": preselect, "auto_prune": auto_prune,
    }


def proposal(repository: object, name: object, retention: object = 10,
             *, origin: str) -> dict[str, object]:
    repo = normalize_repo(repository)
    label = name if type(name) is str and name.strip() else repo.split("/")[1]
    if type(label) is not str:
        raise CatalogError("invalid project label")
    ident = re.sub(r"[^a-z0-9_]", "_", repo.split("/")[1].casefold()).strip("_")
    ident = _KNOWN_PROJECT_IDS.get(repo.casefold(), ident[:55] or "project")
    if not ident[0].isalpha():
        ident = "project_" + ident
    if not _PROJECT_ID.fullmatch(ident):
        raise CatalogError("invalid project identity")
    return sanitize_entry({
        "project_id": ident, "name": label.strip(), "repository": repo,
        "manifest_path": _MANIFEST, "origin": origin,
        "status": "pending_review", "backup_retention": retention,
        "batch_preselect": True,
    })


def v1_proposals(config_entries: object) -> list[dict[str, object]]:
    """Read only known V1 subentry fields; never copy access tokens."""
    try:
        v1_entries = config_entries.async_entries("deploy_relay")
    except (AttributeError, TypeError, ValueError):
        raise CatalogError("V1 inventory unavailable") from None
    if not isinstance(v1_entries, (list, tuple)):
        raise CatalogError("V1 inventory unavailable")
    records: dict[str, dict[str, object]] = {}
    for entry in v1_entries:
        subentries = getattr(entry, "subentries", None)
        if not isinstance(subentries, Mapping):
            continue
        for sub in subentries.values():
            if getattr(sub, "subentry_type", None) != "project":
                continue
            data = getattr(sub, "data", None)
            if not isinstance(data, Mapping):
                raise CatalogError("V1 project metadata unavailable")
            candidate = proposal(
                data.get("repository"),
                data.get("project_name") or getattr(sub, "title", None),
                data.get("backup_retention", DEFAULT_RETENTION),
                origin="v1_import",
            )
            key = candidate["repository"].casefold()
            if key in records:
                raise CatalogError("duplicate V1 project")
            records[key] = candidate
            if len(records) > MAX_PROJECTS:
                raise CatalogError("V1 catalog too large")
    return sorted(records.values(), key=lambda row: row["repository"].casefold())


class ProjectCatalog:
    def __init__(self, store: CatalogStore) -> None:
        self._store = store
        self._lock = asyncio.Lock()
        self._records: list[dict[str, object]] | None = None
        self._picker_batch_position: int = 0

    async def load(self) -> None:
        try:
            obj = await self._store.async_load()
        except Exception:
            raise CatalogError("catalog load failed") from None
        if obj is None:
            self._records = []
            self._picker_batch_position = 0
            return
        if type(obj) is not dict or not {"schema", "projects"} <= set(obj) or set(obj) - {"schema", "projects", "picker_batch_position"} or obj["schema"] != SCHEMA:
            raise CatalogError("unknown catalog schema")
        data = obj["projects"]
        if type(data) is not list or len(data) > MAX_PROJECTS:
            raise CatalogError("invalid catalog size")
        rows = [sanitize_entry(r) for r in data]
        # Existing catalogs already stored the erroneous generated ID.
        # Migrate only the exact known old identity and repository pairing;
        # preserve explicit/custom IDs and reject any resulting collisions.
        for row in rows:
            canonical = _KNOWN_PROJECT_IDS.get(row["repository"].casefold())
            legacy = re.sub(r"[^a-z0-9_]", "_", row["repository"].split("/")[1].casefold()).strip("_")[:55]
            if canonical and row["project_id"] == legacy:
                row["project_id"] = canonical
        batch_position = obj.get("picker_batch_position", len(rows))
        if type(batch_position) is not int or not 0 <= batch_position <= len(rows):
            raise CatalogError("invalid picker position")
        keys = [r["repository"].casefold() for r in rows]
        if len(set(keys)) != len(keys):
            raise CatalogError("duplicate catalog record")
        ids = [r["project_id"] for r in rows]
        if len(set(ids)) != len(ids):
            raise CatalogError("duplicate managed target identity")
        self._records = rows
        self._picker_batch_position = batch_position

    @property
    def picker_batch_position(self) -> int:
        if self._records is None:
            raise CatalogError("catalog unavailable")
        return min(self._picker_batch_position, len(self._records))

    def list(self) -> list[dict[str, object]]:
        if self._records is None:
            raise CatalogError("catalog unavailable")
        return [dict(record) for record in self._records]

    async def _save(self, records: list[dict[str, object]]) -> None:
        if self._records is None:
            raise CatalogError("catalog unavailable")
        if len(records) > MAX_PROJECTS:
            raise CatalogError("catalog full")
        if (len({r["project_id"] for r in records}) != len(records)
            or len({r["repository"].casefold() for r in records}) != len(records)):
            raise CatalogError("duplicate managed target identity")
        position = self._picker_batch_position
        if position == len(self._records) and len(records) > len(self._records):
            position = len(records)  # legacy trailing batch remains trailing after additions
        position = min(position, len(records))
        try:
            await self._store.async_save({"schema": SCHEMA, "projects": records,
                                          "picker_batch_position": position})
        except Exception:
            raise CatalogError("catalog save failed") from None
        self._records = records
        self._picker_batch_position = position

    async def add(self, repository: str, name: str, note: str = "", active: bool = True,
                  access_mode: str = "read_only") -> dict[str, object]:
        candidate = proposal(repository, name, origin="manual")
        candidate = sanitize_entry({**candidate, "note": note, "active": active, "access_mode": access_mode})
        async with self._lock:
            rows = self.list()
            if any(x["repository"].casefold() == candidate["repository"].casefold() for x in rows):
                raise CatalogError("project already recorded")
            await self._save(rows + [candidate])
            return dict(candidate)

    async def import_v1(self, config_entries: object, repositories: list[str]) -> dict[str, int]:
        proposals = v1_proposals(config_entries)
        if type(repositories) is not list or len(repositories) > MAX_PROJECTS:
            raise CatalogError("invalid selection")
        selected = [normalize_repo(value).casefold() for value in repositories]
        if len(set(selected)) != len(selected):
            raise CatalogError("duplicate selection")
        allowed = {p["repository"].casefold() for p in proposals}
        if any(value not in allowed for value in selected):
            raise CatalogError("unknown V1 project")
        proposals = [p for p in proposals if p["repository"].casefold() in selected]
        async with self._lock:
            rows = self.list()
            have = {x["repository"].casefold() for x in rows}
            fresh = [x for x in proposals if x["repository"].casefold() not in have]
            if fresh:
                await self._save(rows + fresh)
            return {"added": len(fresh), "already_present": len(proposals)-len(fresh)}

    async def move(self, repository: str, direction: int) -> None:
        repo = normalize_repo(repository)
        if type(direction) is not int or direction not in (-1, 1):
            raise CatalogError("invalid direction")
        async with self._lock:
            rows = self.list()
            idx = next((i for i, p in enumerate(rows) if p["repository"].casefold() == repo.casefold()), None)
            if idx is None:
                raise CatalogError("unknown project")
            target = idx + direction
            if 0 <= target < len(rows):
                rows[idx], rows[target] = rows[target], rows[idx]
                await self._save(rows)

    async def move_picker_batch(self, direction: int) -> int:
        """Move only the synthetic UI entry; project catalog order stays intact."""
        if type(direction) is not int or direction not in (-1, 1):
            raise CatalogError("invalid picker movement")
        async with self._lock:
            current = self.picker_batch_position
            target = current + direction
            if not 0 <= target <= len(self.list()):
                raise CatalogError("picker boundary")
            self._picker_batch_position = target
            try:
                await self._save(self.list())
            except CatalogError:
                self._picker_batch_position = current
                raise
            return self._picker_batch_position

    async def configure(self, repository: str, new_repository: str, name: str, note: str, active: bool, access_mode: str | None = None) -> None:
        repo = normalize_repo(repository)
        replacement = normalize_repo(new_repository)
        async with self._lock:
            rows = self.list()
            idx = next((i for i, p in enumerate(rows) if p["repository"].casefold() == repo.casefold()), None)
            if idx is None or any(i != idx and p["repository"].casefold() == replacement.casefold() for i,p in enumerate(rows)):
                raise CatalogError("project missing or duplicate")
            candidate = sanitize_entry({**rows[idx], "repository":replacement, "name":name.strip() or replacement.split("/")[1] if type(name) is str else name, "note":note, "active":active,
                                         "access_mode":rows[idx].get("access_mode","read_only") if access_mode is None else access_mode})
            rows[idx] = candidate
            await self._save(rows)

    async def remove(self, repository: str) -> None:
        repo = normalize_repo(repository)
        async with self._lock:
            rows = self.list()
            after = [p for p in rows if p["repository"].casefold() != repo.casefold()]
            if len(rows) == len(after):
                raise CatalogError("unknown project")
            await self._save(after)

    async def set_retention(self, repository: str, retention: int) -> dict[str, object]:
        value = normalize_repo(repository)
        if type(retention) is not int or not MIN_RETENTION <= retention <= MAX_RETENTION:
            raise CatalogError("invalid retention")
        async with self._lock:
            rows = self.list()
            found = next((i for i, x in enumerate(rows)
                          if x["repository"].casefold() == value.casefold()), None)
            if found is None:
                raise CatalogError("project not found")
            rows[found] = sanitize_entry({**rows[found], "backup_retention": retention})
            await self._save(rows)
            return dict(rows[found])

    async def set_auto_prune(self, repository: str, enabled: bool) -> dict[str, object]:
        """Opt-in automatic backup rotation; disabled by default."""
        repo = normalize_repo(repository)
        if type(enabled) is not bool:
            raise CatalogError("invalid automatic rotation flag")
        async with self._lock:
            rows = self.list()
            idx = next((i for i, x in enumerate(rows)
                        if x["repository"].casefold() == repo.casefold()), None)
            if idx is None:
                raise CatalogError("project not found")
            rows[idx] = sanitize_entry({**rows[idx], "auto_prune": enabled})
            await self._save(rows)
            return dict(rows[idx])

    async def set_batch_preselect(self, repository: str, enabled: bool) -> dict[str, object]:
        repo = normalize_repo(repository)
        if type(enabled) is not bool:
            raise CatalogError("invalid batch preselection")
        async with self._lock:
            rows = self.list()
            idx = next((i for i, x in enumerate(rows)
                        if x["repository"].casefold() == repo.casefold()), None)
            if idx is None:
                raise CatalogError("project not found")
            if rows[idx]["batch_preselect"] == enabled:
                return dict(rows[idx])
            rows[idx] = sanitize_entry({**rows[idx], "batch_preselect": enabled})
            await self._save(rows)
            return dict(rows[idx])

    def batch_preview(self, repositories: object) -> dict[str, object]:
        """Frozen read-only identity preview; not a Git update or install plan."""
        if type(repositories) is not list or len(repositories) > MAX_PROJECTS:
            raise CatalogError("invalid batch selection")
        requested: list[str] = []
        for repo in repositories:
            if type(repo) is not str:
                raise CatalogError("invalid batch project")
            requested.append(normalize_repo(repo).casefold())
        if len(set(requested)) != len(requested):
            raise CatalogError("duplicate batch project")
        available = {r["repository"].casefold(): r for r in self.list()}
        if any(repo not in available for repo in requested):
            raise CatalogError("unknown batch project")
        ordered = [p["repository"].casefold() for p in self.list() if p.get("active", True) and p["repository"].casefold() in requested]
        if len(ordered) != len(requested):
            raise CatalogError("inactive project selected")
        return {
            "schema": "dra-v2-dev-batch-preview.v1",
            "selected": [
                {"repository": available[repo]["repository"],
                 "project_id": available[repo]["project_id"],
                 "name": available[repo]["name"],
                 "status": "not_checked"}
                for repo in ordered
            ],
            "count": len(requested),
            "sources_verified": False,
            "installation_enabled": False,
        }
