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
    include_prereleases: bool = False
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
    prerelease: bool = False


def safe_component(value):
    if not isinstance(value, str) or not value:
        return False
    if value.startswith(".") or value.endswith((" ", ".")):
        return False
    return not re.search(r'[\\/:*?"<>|\x00-\x1f\x7f\ud800-\udfff]', value)


def safe_manual_path(value):
    if not isinstance(value, str):
        return False
    parts = value.split("/")
    return all(map(safe_component, parts)) and parts[0].lower() != "github"


def valid_text(value):
    return isinstance(value, str) and not re.search(r"[\ud800-\udfff]", value)


def nonempty_text(value):
    return valid_text(value) and bool(value.strip())


def positive_integer(value):
    return type(value) is int and value > 0


def executable_filename(value):
    return safe_component(value) and value.lower().endswith(".exe")


def valid_pattern(pattern):
    if not nonempty_text(pattern):
        return False
    if re.search(r'[\\/:\x00-\x1f]', pattern):
        return False
    # Strip complete character classes before looking for unmatched brackets.
    remainder = re.sub(r"\[(?>!?)(?:\][^\]]*|[^\]][^\]]*)\]", "", pattern)
    return not re.search(r"[\[\]]", remainder) and "(?!)" not in fnmatch.translate(pattern)


def parse_project(entry):
    name = entry.get("name")
    if not nonempty_text(name):
        raise ValueError("name must be a nonempty string")
    description = entry.get("description")
    if description is not None and not valid_text(description):
        raise ValueError("description must be a string")
    if ("github" in entry) == ("path" in entry):
        raise ValueError("supply exactly one of github or path")
    source = manual_source(entry) if "path" in entry else github_source(entry)
    return Project(entry["id"], name.strip(), description, **source)


def manual_source(entry):
    path = entry["path"]
    if not safe_manual_path(path):
        raise ValueError("path must be relative to downloads and outside the github directory")
    version = entry.get("version")
    if version is not None and not nonempty_text(version):
        raise ValueError("version must be a nonempty string")
    if {"asset_pattern", "include_prereleases"} & entry.keys():
        raise ValueError("asset_pattern and include_prereleases require a GitHub source")
    return {"path": path, "version": version}


def github_source(entry):
    pattern = entry.get("asset_pattern")
    if "asset_pattern" in entry and not valid_pattern(pattern):
        raise ValueError("asset_pattern must be a filename glob with valid character classes")
    if "version" in entry:
        raise ValueError("GitHub versions come from the release tag")
    return {
        "repository": parse_repository(entry["github"]),
        "asset_pattern": pattern,
        "include_prereleases": prerelease_option(entry),
    }


def prerelease_option(entry):
    enabled = entry.get("include_prereleases", False)
    if type(enabled) is not bool:
        raise ValueError("include_prereleases must be a boolean")
    return enabled


def parse_repository(url):
    match = REPOSITORY.fullmatch(url) if isinstance(url, str) else None
    if not match:
        raise ValueError("github must be an HTTPS github.com owner/repository URL")
    owner, repository = match.groups()
    repository = repository.lower().removesuffix(".git")
    if not safe_component(repository):
        raise ValueError("invalid GitHub repository name")
    return f"{owner.lower()}/{repository}"


def entry_id(entry):
    return entry.get("id") if isinstance(entry, dict) else None


def catalog_project(entry, counts):
    project_id = entry_id(entry)
    if not isinstance(project_id, str) or not PROJECT_ID.fullmatch(project_id):
        raise ValueError("id must be 1-64 lowercase letters, digits, hyphens or underscores, starting alphanumeric")
    if counts[project_id] > 1:
        raise ValueError(f"duplicate id '{project_id}'")
    return parse_project(entry)


def read_catalog(settings):
    with settings.config.open(encoding="utf-8-sig") as stream:
        entries = json.load(stream)["downloads"]
    if not isinstance(entries, list):
        raise ValueError("downloads must be an array")
    return entries


def load_catalog(settings):
    try:
        entries = read_catalog(settings)
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        LOG.error("Cannot read downloads configuration %s. Expected an object with a downloads array.", settings.config)
        return {}, 1

    ids = Counter(project_id for project_id in map(entry_id, entries) if isinstance(project_id, str))
    projects = {}
    errors = 0
    for index, entry in enumerate(entries, 1):
        try:
            project = catalog_project(entry, ids)
            projects[project.id] = project
        except ValueError as exc:
            LOG.error("Downloads entry %d is invalid (%s)", index, exc)
            errors += 1
    return projects, errors


def read_state(settings):
    with settings.state.open(encoding="utf-8") as stream:
        state = json.load(stream)
    if not isinstance(state, dict):
        raise ValueError("expected a state object")
    return state


def load_state(settings, *, writing=False):
    try:
        return read_state(settings)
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
    if not project.repository:
        return {}
    source = state.get(project.id)
    if not isinstance(source, dict) or source.get("repository") != project.repository:
        return {}
    return source if type(source.get("restricted")) is bool else {}


def project_records(state, project):
    records = project_state(state, project).get("publications")
    if not isinstance(records, list):
        return []
    return [{"prerelease": False, **record} for record in records if valid_record(record, project.repository)]


RECORD_FIELDS = {
    "restricted": lambda value: type(value) is bool,
    "artifact": lambda value: isinstance(value, str) and ARTIFACT.fullmatch(value),
    "sha256": lambda value: isinstance(value, str) and SHA256.fullmatch(value),
    "filename": executable_filename,
    "size": positive_integer,
    "version": nonempty_text,
}


def valid_record(record, repository):
    if not isinstance(record, dict) or record.get("repository") != repository:
        return False
    if type(record.get("prerelease", False)) is not bool:
        return False
    return all(validate(record.get(field)) for field, validate in RECORD_FIELDS.items())


def checked_path(root, parts):
    """Reject links, including links to other locations inside the storage tree."""
    paths = [root]
    for part in parts:
        paths.append(paths[-1] / part)
    if any(path.is_symlink() or path.is_junction() for path in paths):
        raise ValueError("symlinks and junctions are forbidden in download storage")
    return paths[-1]


def managed_path(settings, project, artifact):
    return checked_path(settings.downloads, ("github", project.id, f"{artifact}.exe"))


def file_info(path):
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or not info.st_size:
        raise ValueError("installer must be a nonempty file")
    return info


def manual_installer(settings, project):
    path = checked_path(settings.downloads, project.path.split("/"))
    info = file_info(path)
    updated = datetime.fromtimestamp(info.st_mtime, timezone.utc)
    return Installer(path, path.name, project.version, info.st_size, updated)


def published_installer(settings, project, record):
    if record["prerelease"] and not project.include_prereleases:
        return None
    path = managed_path(settings, project, record["artifact"])
    size = file_info(path).st_size
    if size != record["size"]:
        raise ValueError("installer size differs from published size")
    return Installer(
        path, record["filename"], record["version"], size,
        timestamp(record.get("downloaded_at")), record["artifact"], record["sha256"], record["prerelease"],
    )


def local_installer(settings, project, record=None):
    try:
        if project.path:
            return manual_installer(settings, project)
        if record:
            return published_installer(settings, project, record)
    except (OSError, ValueError, OverflowError):
        pass
    return None
