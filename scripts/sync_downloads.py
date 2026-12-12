"""Synchronize the latest stable GitHub installers to local MFHome storage."""

import argparse
import fnmatch
import hashlib
import http.client
import json
import logging
import os
import sys
import tempfile
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "srcMFHome"))

from download_catalog import (  # noqa: E402
    SHA256, Settings, load_catalog, load_state, local_installer, managed_path,
    project_records, project_state, safe_component, timestamp, valid_text,
)

LOG = logging.getLogger(__name__)
API = "https://api.github.com"
ASSET_HOSTS = {"release-assets.githubusercontent.com", "objects.githubusercontent.com",
               "github-releases.githubusercontent.com"}
NETWORK_ERRORS = (OSError, http.client.HTTPException)
CHUNK_SIZE = 1024 * 1024
RETRY_STATE_KEY = "_github_retry_at"


class SyncError(Exception):
    pass


class GitHubError(SyncError):
    def __init__(self, status):
        self.status = status
        reason = {
            401: "check the GitHub token",
            403: "check repository access and token permissions",
            404: "repository, published stable release, or asset could not be found",
        }.get(status, "request failed")
        super().__init__(f"GitHub HTTP {status} ({reason})")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def retry_after(value):
    if value:
        try:
            return max(0, int(value))
        except ValueError:
            try:
                return max(0, parsedate_to_datetime(value).timestamp() - time.time())
            except (ValueError, OverflowError):
                pass
    return 0


class GitHub:
    def __init__(self, token=None, opener=None, sleeper=time.sleep):
        self.token = token
        self.opener = opener or build_opener(NoRedirect()).open
        self.sleep = sleeper
        self.rate_limited_until = 0

    def open(self, path, *, binary=False, authenticated=False):
        if time.time() < self.rate_limited_until:
            raise SyncError("GitHub rate limit is active. Try again after the indicated wait.")
        url = API + path
        retries = 0
        redirects = 0
        while True:
            target = urlsplit(url)
            headers = {
                "User-Agent": "MFHome-download-sync",
                "Accept": "application/octet-stream" if binary else "application/vnd.github+json",
            }
            if target.hostname == "api.github.com":
                headers["X-GitHub-Api-Version"] = "2022-11-28"
                if authenticated and self.token:
                    if not self.token.isascii() or not self.token.isprintable() or " " in self.token:
                        raise SyncError("GitHub token contains invalid characters")
                    headers["Authorization"] = f"Bearer {self.token}"
            try:
                response = self.opener(Request(url, headers=headers), timeout=30)
                if response.status != 200:
                    response.close()
                    raise GitHubError(response.status)
                return response
            except HTTPError as exc:
                with exc:
                    status = exc.code
                    delay = retry_after(exc.headers.get("Retry-After"))
                    if status in (301, 302, 303, 307, 308):
                        url = self.redirect(url, exc.headers.get("Location"), binary)
                        redirects += 1
                        if redirects > 5:
                            raise SyncError("GitHub sent too many redirects") from None
                        continue
                    self.check_rate_limit(exc, delay)
                if status not in (408, 500, 502, 503, 504) or retries >= 2 or delay > 10:
                    raise GitHubError(status) from None
            except NETWORK_ERRORS:
                if retries >= 2:
                    raise SyncError("GitHub connection failed or timed out") from None
                delay = 0
            except ValueError:
                raise SyncError("GitHub request was malformed") from None
            retries += 1
            self.sleep(max(delay, 2 ** (retries - 1)))

    @staticmethod
    def redirect(url, location, binary):
        try:
            new_url = urljoin(url, location or "")
            target = urlsplit(new_url)
        except ValueError:
            raise SyncError("GitHub returned a malformed redirect") from None
        hosts = {"api.github.com"} | (ASSET_HOSTS if binary else set())
        if not location or target.scheme != "https" or target.netloc not in hosts:
            raise SyncError("GitHub returned an unexpected download redirect")
        return new_url

    def check_rate_limit(self, error, delay):
        if error.code not in (403, 429):
            return
        remaining = error.headers.get("X-RateLimit-Remaining")
        if remaining == "0":
            reset = error.headers.get("X-RateLimit-Reset", "")
            if reset.isascii() and reset.isdigit() and len(reset) <= 12:
                delay = max(delay, int(reset) - time.time())
        secondary = error.code == 403 and error.fp and b"rate limit" in error.read(8192).lower()
        if remaining == "0" or secondary or error.code == 429 or delay:
            delay = max(60, delay)
            self.rate_limited_until = time.time() + delay
            raise SyncError(f"GitHub rate limit reached. Wait at least {int(delay + 0.999)} seconds before retrying.")

    def latest_release(self, project):
        path = f"/repos/{project.repository}/releases/latest"
        try:
            response = self.open(path)
            restricted = False
        except GitHubError as exc:
            if exc.status != 404 or not self.token:
                raise
            response = self.open(path, authenticated=True)
            restricted = True
        try:
            with response:
                payload = response.read(16 * CHUNK_SIZE + 1)
            if len(payload) > 16 * CHUNK_SIZE:
                raise SyncError("GitHub release metadata exceeds 16 MiB")
            return json.loads(payload), restricted
        except (ValueError, RecursionError):
            raise SyncError("GitHub returned invalid release metadata") from None
        except NETWORK_ERRORS:
            raise SyncError("GitHub release metadata download was interrupted") from None

    def asset(self, project, metadata):
        return self.open(
            f"/repos/{project.repository}/releases/assets/{metadata['asset_id']}",
            binary=True, authenticated=metadata["restricted"],
        )


def select_asset(project, release, restricted):
    if (not isinstance(release, dict) or release.get("draft") is not False
            or release.get("prerelease") is not False):
        raise SyncError("GitHub did not return a published stable release")
    if (type(release.get("id")) is not int or release["id"] <= 0
            or not valid_text(release.get("tag_name")) or not release["tag_name"]
            or not isinstance(release.get("assets"), list)):
        raise SyncError("GitHub returned incomplete release metadata")
    candidates = [
        asset for asset in release["assets"]
        if isinstance(asset, dict) and asset.get("state") == "uploaded"
        and isinstance(asset.get("name"), str) and asset["name"].lower().endswith(".exe")
        and (not project.asset_pattern or fnmatch.fnmatchcase(asset["name"].lower(), project.asset_pattern.lower()))
    ]
    if len(candidates) != 1:
        raise SyncError(f"found {len(candidates)} matching uploaded .exe assets. Check the release and asset_pattern.")
    asset = candidates[0]
    if (type(asset.get("id")) is not int or asset["id"] <= 0 or not safe_component(asset["name"])
            or type(asset.get("size")) is not int or asset["size"] <= 0):
        raise SyncError("GitHub returned invalid installer metadata")
    try:
        timestamp(asset.get("updated_at"))
    except (ValueError, OverflowError):
        raise SyncError("GitHub returned an invalid asset modification timestamp") from None
    digest = asset.get("digest")
    if digest and (not isinstance(digest, str) or not digest.startswith("sha256:")
                   or not SHA256.fullmatch(digest[7:].lower())):
        raise SyncError("GitHub returned an invalid asset SHA-256 digest")
    return {
        "repository": project.repository, "restricted": restricted, "version": release["tag_name"],
        "release_id": release["id"], "asset_id": asset["id"], "filename": asset["name"],
        "size": asset["size"], "asset_updated_at": asset["updated_at"],
        "asset_digest": digest[7:].lower() if digest else None,
    }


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
    return (header[:4] == b"PE\0\0" and flags & 0x2002 == 0x0002
            and header[24:26] in (b"\x0b\x01", b"\x0b\x02")
            and 2 <= optional_size <= size - offset - 24)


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


def publish_binary(github, project, metadata, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    with staging_file(destination.parent) as (stream, temporary):
        digest = hashlib.sha256()
        size = 0
        try:
            with github.asset(project, metadata) as response:
                while chunk := response.read(CHUNK_SIZE):
                    size += len(chunk)
                    if size > metadata["size"]:
                        raise SyncError("installer is larger than the expected size")
                    digest.update(chunk)
                    stream.write(chunk)
        except NETWORK_ERRORS as exc:
            raise SyncError(f"installer transfer or staging write failed ({type(exc).__name__})") from None
        if size != metadata["size"]:
            raise SyncError("installer is smaller than the expected size")
        if not is_windows_executable(stream, size):
            raise SyncError("asset is not a Windows PE executable")
        sha256 = digest.hexdigest()
        if metadata["asset_digest"] and sha256 != metadata["asset_digest"]:
            raise SyncError("installer failed SHA-256 verification")
        stream.flush()
        os.fsync(stream.fileno())
        stream.close()
        temporary.chmod(0o640)
        os.replace(temporary, destination)
    return sha256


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


def sync_project(settings, github, state, project, dry_run, retention):
    release, restricted = github.latest_release(project)
    records = project_records(state, project)
    if restricted and not dry_run:
        source = {"repository": project.repository, "restricted": True, "publications": records}
        if state.get(project.id) != source:
            write_state(settings, {**state, project.id: source})
            state[project.id] = source
    metadata = select_asset(project, release, restricted)
    current = records[0] if records else None
    if (current and all(current.get(key) == value for key, value in metadata.items())
            and verified_record(settings, project, current)):
        if not dry_run and not restricted and project_state(state, project).get("restricted"):
            source = {**state[project.id], "restricted": False}
            write_state(settings, {**state, project.id: source})
            state[project.id] = source
        LOG.info("%s: %s is already current", project.id, metadata["version"])
        return
    if dry_run:
        LOG.info("%s: would synchronize %s (%s)", project.id, metadata["version"], metadata["filename"])
        return

    artifact = uuid4().hex
    destination = managed_path(settings, project, artifact)
    digest = publish_binary(github, project, metadata, destination)
    record = dict(metadata, artifact=artifact, sha256=digest,
                  downloaded_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    kept = []
    for old in records:
        if len(kept) >= retention - 1:
            break
        if verified_record(settings, project, old):
            kept.append(old)
    source = {"repository": project.repository, "restricted": restricted, "publications": [record, *kept]}
    updated = {**state, project.id: source}
    try:
        for directory in (destination.parent, destination.parent.parent, settings.downloads, settings.data):
            flush_directory(directory)
        durable = write_state(settings, updated)
    except OSError:
        destination.unlink(missing_ok=True)
        raise
    state.update(updated)
    LOG.info("%s: published %s (%s)", project.id, metadata["version"], metadata["filename"])
    if not durable:
        return
    retained = {item["artifact"] for item in kept}
    for old in records:
        # Only files described by previously published state may be pruned.
        if old["artifact"] in retained:
            continue
        try:
            managed_path(settings, project, old["artifact"]).unlink(missing_ok=True)
        except (OSError, ValueError):
            LOG.warning("%s: could not remove retired installer %s", project.id, old["artifact"])


def run_sync(settings, github, *, project_id=None, dry_run=False, retention=2):
    projects, errors = load_catalog(settings)
    if project_id and project_id not in projects:
        LOG.error("Requested project is missing or invalid")
        return 1
    selected = [project for project in projects.values() if not project_id or project.id == project_id]
    if project_id and not selected[0].repository:
        LOG.info("%s: managed manually", project_id)
    if not any(project.repository for project in selected):
        return int(bool(errors))

    with nullcontext() if dry_run else sync_lock(settings):
        state = load_state(settings, writing=not dry_run)
        retry_at = state.get(RETRY_STATE_KEY, 0)
        if isinstance(retry_at, (int, float)) and time.time() < retry_at < 10**12:
            github.rate_limited_until = max(github.rate_limited_until, retry_at)
        for project in selected:
            if not project.repository:
                continue
            try:
                sync_project(settings, github, state, project, dry_run, retention)
            except (SyncError, OSError, ValueError) as exc:
                LOG.error("%s: %s", project.id, exc)
                errors += 1
        if not dry_run and github.rate_limited_until > time.time() and github.rate_limited_until != retry_at:
            state[RETRY_STATE_KEY] = github.rate_limited_until
            write_state(settings, state)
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
        return run_sync(Settings.from_env(), GitHub(os.environ.get("MFHOME_DOWNLOADS_GITHUB_TOKEN")),
                        retention=retention, **vars(args))
    except (SyncError, OSError) as exc:
        LOG.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
