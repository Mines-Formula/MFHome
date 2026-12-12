"""Synchronize the latest stable GitHub installers to local MFHome storage."""

import argparse
import hashlib
import json
import logging
import os
import sys
import tempfile
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "srcMFHome"))

from download_catalog import (  # noqa: E402
    Settings, load_catalog, load_state, local_installer, managed_path, project_records,
)

from github_releases import CHUNK_SIZE, NETWORK_ERRORS, GitHub, SyncError, select_asset  # noqa: E402

LOG = logging.getLogger(__name__)
RETRY_STATE_KEY = "_github_retry_at"


@dataclass(frozen=True)
class SyncOptions:
    project_id: str | None = None
    dry_run: bool = False
    retention: int = 2


def is_windows_executable(stream, size):
    stream.seek(0)
    dos = stream.read(64)
    if len(dos) != 64 or dos[:2] != b"MZ":
        return False
    offset = int.from_bytes(dos[60:64], "little")
    if not 64 <= offset <= size - 26:
        return False
    stream.seek(offset)
    header = stream.read(26)
    optional_size = int.from_bytes(header[20:22], "little")
    flags = int.from_bytes(header[22:24], "little")
    return all((
        header[:4] == b"PE\0\0",
        flags & 0x2002 == 0x0002,
        header[24:26] in (b"\x0b\x01", b"\x0b\x02"),
        2 <= optional_size <= size - offset - 24,
    ))


def verified_record(settings, project, record):
    installer = local_installer(settings, project, record)
    if installer is None:
        return False
    try:
        with installer.path.open("rb") as stream:
            if not is_windows_executable(stream, installer.size):
                return False
            stream.seek(0)
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError:
        return False
    return digest == installer.sha256 and digest == (record.get("asset_digest") or digest)


@contextmanager
def staging_file(directory):
    with tempfile.NamedTemporaryFile(mode="w+b", prefix=".mfhome-", suffix=".tmp",
                                     dir=directory, delete=False) as stream:
        path = Path(stream.name)
        try:
            yield stream, path
        finally:
            stream.close()
            path.unlink(missing_ok=True)


def stream_installer(response, stream, expected_size):
    digest = hashlib.sha256()
    size = 0
    while chunk := response.read(CHUNK_SIZE):
        size += len(chunk)
        if size > expected_size:
            raise SyncError("installer is larger than the expected size")
        digest.update(chunk)
        stream.write(chunk)
    if size != expected_size:
        raise SyncError("installer is smaller than the expected size")
    return digest.hexdigest()


def stage_installer(github, project, metadata, stream):
    try:
        with github.asset(project, metadata) as response:
            digest = stream_installer(response, stream, metadata["size"])
    except NETWORK_ERRORS as exc:
        raise SyncError(f"installer transfer or staging write failed ({type(exc).__name__})") from None
    if not is_windows_executable(stream, metadata["size"]):
        raise SyncError("asset is not a Windows PE executable")
    if metadata["asset_digest"] and digest != metadata["asset_digest"]:
        raise SyncError("installer failed SHA-256 verification")
    return digest


def publish_binary(github, project, metadata, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    with staging_file(destination.parent) as (stream, temporary):
        digest = stage_installer(github, project, metadata, stream)
        stream.flush()
        os.fsync(stream.fileno())
        stream.close()
        temporary.chmod(0o640)
        os.replace(temporary, destination)
    return digest


def flush_directory(path):
    if os.name == "posix":
        descriptor = os.open(path, os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def write_state(settings, state):
    with staging_file(settings.data) as (stream, temporary):
        stream.write((json.dumps(state, indent=2) + "\n").encode("utf-8"))
        stream.flush()
        os.fsync(stream.fileno())
        stream.close()
        temporary.chmod(0o640)
        os.replace(temporary, settings.state)
    # The state is already visible after replace. If its directory cannot be
    # flushed, keep the previous binaries in case a restart restores old state.
    try:
        flush_directory(settings.data)
    except OSError:
        LOG.warning("Download state was published, but directory sync failed. Retired installers were kept.")
        return False
    return True


@contextmanager
def sync_lock(settings):
    settings.data.mkdir(parents=True, exist_ok=True)
    with (settings.data / ".download-sync.lock").open("a+b") as stream:
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            raise SyncError("another download synchronization is running") from None
        yield


def matches_publication(records, metadata):
    current = records[0] if records else None
    return current and all(current.get(key) == value for key, value in metadata.items())


def prune_retired(settings, project, records, kept):
    retained = {record["artifact"] for record in kept}
    for old in records:
        # Only files described by previously published state may be pruned.
        if old["artifact"] in retained:
            continue
        try:
            managed_path(settings, project, old["artifact"]).unlink(missing_ok=True)
        except (OSError, ValueError):
            LOG.warning("%s: could not remove retired installer %s", project.id, old["artifact"])


class Synchronizer:
    def __init__(self, settings, github, *, dry_run, retention):
        self.settings = settings
        self.github = github
        self.dry_run = dry_run
        self.retention = retention
        self.state = load_state(settings, writing=not dry_run)

    def update_source(self, project, restricted, publications):
        source = {
            "repository": project.repository, "restricted": restricted, "publications": publications,
        }
        if self.state.get(project.id) == source:
            return True
        durable = write_state(self.settings, {**self.state, project.id: source})
        self.state[project.id] = source
        return durable

    def sync_project(self, project):
        release, restricted = self.github.latest_release(project)
        records = project_records(self.state, project)
        if restricted and not self.dry_run:
            self.update_source(project, True, records)

        metadata = select_asset(project, release, restricted)
        if matches_publication(records, metadata) and verified_record(self.settings, project, records[0]):
            self.confirm_current(project, restricted, records, metadata)
            return
        if self.dry_run:
            LOG.info("%s: would synchronize %s (%s)", project.id, metadata["version"], metadata["filename"])
            return
        self.publish_project(project, metadata, records)

    def confirm_current(self, project, restricted, records, metadata):
        if not self.dry_run:
            self.update_source(project, restricted, records)
        LOG.info("%s: %s is already current", project.id, metadata["version"])

    def previous_installers(self, project, records):
        kept = []
        for old in records:
            if len(kept) >= self.retention - 1:
                break
            if verified_record(self.settings, project, old):
                kept.append(old)
        return kept

    def publish_project(self, project, metadata, records):
        kept = self.previous_installers(project, records)
        artifact = uuid4().hex
        destination = managed_path(self.settings, project, artifact)
        digest = publish_binary(self.github, project, metadata, destination)
        record = dict(metadata, artifact=artifact, sha256=digest,
                      downloaded_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        try:
            flush_publication(self.settings, destination)
            durable = self.update_source(project, metadata["restricted"], [record, *kept])
        except OSError:
            destination.unlink(missing_ok=True)
            raise
        LOG.info("%s: published %s (%s)", project.id, metadata["version"], metadata["filename"])
        if durable:
            prune_retired(self.settings, project, records, kept)

    def synchronize(self, projects):
        retry_at = self.state.get(RETRY_STATE_KEY, 0)
        self.restore_rate_limit(retry_at)
        errors = 0
        for project in projects:
            try:
                self.sync_project(project)
            except (SyncError, OSError, ValueError) as exc:
                LOG.error("%s: %s", project.id, exc)
                errors += 1
        self.save_rate_limit(retry_at)
        return errors

    def restore_rate_limit(self, retry_at):
        if not isinstance(retry_at, (int, float)):
            return
        if time.time() < retry_at < 10**12:
            self.github.rate_limited_until = max(self.github.rate_limited_until, retry_at)

    def save_rate_limit(self, retry_at):
        updated = self.github.rate_limited_until
        if self.dry_run or updated <= time.time():
            return
        if updated != retry_at:
            self.state[RETRY_STATE_KEY] = updated
            write_state(self.settings, self.state)


def flush_publication(settings, destination):
    for directory in (destination.parent, destination.parent.parent, settings.downloads, settings.data):
        flush_directory(directory)


def selected_projects(projects, project_id):
    if not project_id:
        return [project for project in projects.values() if project.repository]
    project = projects.get(project_id)
    if not project:
        raise SyncError("Requested project is missing or invalid")
    if project.repository:
        return [project]
    LOG.info("%s: managed manually", project_id)
    return []


def run_sync(settings, github, options=SyncOptions()):
    projects, errors = load_catalog(settings)
    selected = selected_projects(projects, options.project_id)
    if selected:
        with nullcontext() if options.dry_run else sync_lock(settings):
            sync = Synchronizer(settings, github, dry_run=options.dry_run, retention=options.retention)
            errors += sync.synchronize(selected)
    return int(bool(errors))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", dest="project_id", help="synchronize a single project ID")
    parser.add_argument("--dry-run", action="store_true", help="check for changes without writing any files")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        retention = int(os.environ.get("MFHOME_DOWNLOADS_RETENTION", "2"))
        if retention < 1:
            raise ValueError
    except ValueError:
        parser.error("MFHOME_DOWNLOADS_RETENTION must be a positive integer")
    try:
        options = SyncOptions(retention=retention, **vars(args))
        return run_sync(Settings.from_env(), GitHub(os.environ.get("MFHOME_DOWNLOADS_GITHUB_TOKEN")), options)
    except (SyncError, OSError) as exc:
        LOG.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
