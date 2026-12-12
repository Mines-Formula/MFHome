"""Shared configuration and local installer metadata for Flask and the updater."""

import fnmatch
import json
import logging
import os
import re
import stat
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).parent
LOG = logging.getLogger(__name__)
PROJECT_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
REPOSITORY = re.compile(r"https://github\.com/([a-z0-9-]+)/([a-z0-9_.-]+)/?", re.IGNORECASE | re.ASCII)
ARTIFACT = re.compile(r"[a-f0-9]{32}")
SHA256 = re.compile(r"[a-f0-9]{64}")


@dataclass(frozen=True)
class Settings:
    config: Path
    data: Path

    @classmethod
    def from_env(cls):
        return cls(
            Path(os.environ.get("MFHOME_DOWNLOADS_CONFIG", BASE / "config" / "downloads.json")),
            Path(os.environ.get("MFHOME_DOWNLOADS_DATA_DIR", BASE.parent / "mfhome-data")),
        )

    @property
    def downloads(self):
        return self.data / "downloads"

    @property
    def state(self):
        return self.data / "download_state.json"


@dataclass(frozen=True)
class Project:
    id: str
    name: str
    description: str | None = None
    repository: str | None = None
    asset_pattern: str | None = None
    path: str | None = None
    version: str | None = None


@dataclass(frozen=True)
class Installer:
    path: Path
    filename: str
    version: str | None
    size: int
    updated: datetime
    artifact: str | None = None
    sha256: str | None = None


def safe_component(value):
    return (
        isinstance(value, str)
        and bool(value)
        and not value.startswith(".")
        and not value.endswith((" ", "."))
        and not re.search(r'[\\/:*?"<>|\x00-\x1f\x7f\ud800-\udfff]', value)
    )


def safe_manual_path(value):
    if not isinstance(value, str):
        return False
    parts = value.split("/")
    return all(map(safe_component, parts)) and parts[0].lower() != "github"


def valid_text(value):
    return isinstance(value, str) and not re.search(r"[\ud800-\udfff]", value)


def valid_pattern(pattern):
    if not valid_text(pattern) or not pattern.strip() or re.search(r'[\\/:\x00-\x1f]', pattern):
        return False
    # Strip complete character classes before looking for unmatched brackets.
    remainder = re.sub(r"\[(?:!)?(?:\][^\]]*|[^!\]][^\]]*)\]", "", pattern)
    return not re.search(r"[\[\]]", remainder) and "(?!)" not in fnmatch.translate(pattern)


def parse_project(entry):
    name = entry.get("name")
    if not valid_text(name) or not name.strip():
        raise ValueError("name must be a nonempty string")
    description = entry.get("description")
    if description is not None and not valid_text(description):
        raise ValueError("description must be a string")
    if ("github" in entry) == ("path" in entry):
        raise ValueError("supply exactly one of github or path")
    common = {"id": entry["id"], "name": name.strip(), "description": description}
    if "path" in entry:
        path = entry["path"]
        if not safe_manual_path(path):
            raise ValueError("path must be relative to downloads and outside the github directory")
        version = entry.get("version")
        if version is not None and (not valid_text(version) or not version.strip()):
            raise ValueError("version must be a nonempty string")
        if "asset_pattern" in entry:
            raise ValueError("asset_pattern requires a GitHub source")
        return Project(**common, path=path, version=version)

    url = entry["github"]
    match = REPOSITORY.fullmatch(url) if isinstance(url, str) else None
    if not match:
        raise ValueError("github must be an HTTPS github.com owner/repository URL")
    owner, repository = match.groups()
    repository = repository.lower().removesuffix(".git")
    if not repository or not safe_component(repository):
        raise ValueError("invalid GitHub repository name")
    pattern = entry.get("asset_pattern")
    if "asset_pattern" in entry and not valid_pattern(pattern):
        raise ValueError("asset_pattern must be a filename glob with valid character classes")
    if "version" in entry:
        raise ValueError("GitHub versions come from the release tag")
    return Project(**common, repository=f"{owner.lower()}/{repository}", asset_pattern=pattern)


def load_catalog(settings):
    try:
        with settings.config.open(encoding="utf-8-sig") as stream:
            entries = json.load(stream)["downloads"]
        if not isinstance(entries, list):
            raise ValueError("downloads must be an array")
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        LOG.error("Cannot read downloads configuration %s. Expected an object with a downloads array.", settings.config)
        return {}, 1

    ids = Counter(
        entry["id"] for entry in entries if isinstance(entry, dict) and isinstance(entry.get("id"), str)
    )
    projects = {}
    errors = 0
    for index, entry in enumerate(entries, 1):
        try:
            project_id = entry.get("id") if isinstance(entry, dict) else None
            if not isinstance(project_id, str) or not PROJECT_ID.fullmatch(project_id):
                raise ValueError("id must be 1-64 lowercase letters, digits, hyphens or underscores, starting alphanumeric")
            if ids[project_id] > 1:
                raise ValueError(f"duplicate id '{project_id}'")
            projects[project_id] = parse_project(entry)
        except ValueError as exc:
            LOG.error("Downloads entry %d is invalid (%s)", index, exc)
            errors += 1
    return projects, errors


def load_state(settings, *, writing=False):
    try:
        with settings.state.open(encoding="utf-8") as stream:
            state = json.load(stream)
        if isinstance(state, dict):
            return state
    except FileNotFoundError:
        return {}
    except OSError:
        if writing:
            raise
    except (ValueError, RecursionError):
        pass
    LOG.warning("Cannot read download state %s. GitHub installers without valid state are unavailable.", settings.state)
    return {}


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError("missing timestamp")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def project_state(state, project):
    source = state.get(project.id)
    if (project.repository and isinstance(source, dict) and source.get("repository") == project.repository
            and type(source.get("restricted")) is bool):
        return source
    return {}


def project_records(state, project):
    records = project_state(state, project).get("publications")
    if not isinstance(records, list):
        return []
    return [
        record for record in records
        if isinstance(record, dict)
        and record.get("repository") == project.repository
        and type(record.get("restricted")) is bool
        and isinstance(record.get("artifact"), str) and ARTIFACT.fullmatch(record["artifact"])
        and isinstance(record.get("sha256"), str) and SHA256.fullmatch(record["sha256"])
        and safe_component(record.get("filename")) and record["filename"].lower().endswith(".exe")
        and type(record.get("size")) is int and record["size"] > 0
        and valid_text(record.get("version")) and record["version"]
    ]


def checked_path(root, parts):
    """Reject links, including links to other locations inside the storage tree."""
    path = root
    for part in parts:
        if path.is_symlink() or path.is_junction():
            raise ValueError("symlinks and junctions are forbidden in download storage")
        path /= part
    if path.is_symlink() or path.is_junction():
        raise ValueError("symlinks and junctions are forbidden in download storage")
    return path


def managed_path(settings, project, artifact):
    return checked_path(settings.downloads, ("github", project.id, f"{artifact}.exe"))


def local_installer(settings, project, record=None):
    try:
        if project.path:
            path = checked_path(settings.downloads, project.path.split("/"))
            info = path.stat()
            if stat.S_ISREG(info.st_mode) and info.st_size > 0:
                updated = datetime.fromtimestamp(info.st_mtime, timezone.utc)
                return Installer(path, path.name, project.version, info.st_size, updated)
        elif record:
            path = managed_path(settings, project, record["artifact"])
            info = path.stat()
            if stat.S_ISREG(info.st_mode) and info.st_size == record["size"]:
                return Installer(
                    path, record["filename"], record["version"], info.st_size,
                    timestamp(record.get("downloaded_at")), record["artifact"], record["sha256"],
                )
    except (OSError, ValueError, OverflowError):
        pass
    return None
