"""GitHub REST client and release asset selection for MFHome."""

import fnmatch
import http.client
import json
import re
import time
from email.utils import parsedate_to_datetime
from itertools import count
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from download_catalog import SHA256, nonempty_text, positive_integer, safe_component, timestamp

API = "https://api.github.com"
ASSET_HOSTS = {"release-assets.githubusercontent.com", "objects.githubusercontent.com",
               "github-releases.githubusercontent.com"}
NETWORK_ERRORS = (OSError, http.client.HTTPException)
CHUNK_SIZE = 1024 * 1024
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
TRANSIENT_STATUSES = {408, 500, 502, 503, 504}


class SyncError(Exception):
    pass


class GitHubError(SyncError):
    def __init__(self, status):
        self.status = status
        reason = {
            401: "check the GitHub token",
            403: "check repository access and token permissions",
            404: "repository, published release, or asset could not be found",
        }.get(status, "request failed")
        super().__init__(f"GitHub HTTP {status} ({reason})")


class RetryableError(SyncError):
    def __init__(self, message, delay=0):
        super().__init__(message)
        self.delay = delay


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def retry_after(value):
    if not value:
        return 0
    try:
        return max(0, int(value))
    except ValueError:
        return retry_date(value)


def retry_date(value):
    try:
        return max(0, parsedate_to_datetime(value).timestamp() - time.time())
    except (ValueError, OverflowError):
        return 0


def authorization_header(token):
    if not re.fullmatch(r"[!-~]+", token):
        raise SyncError("GitHub token contains invalid characters")
    return f"Bearer {token}"


def rate_limit_reset(headers):
    reset = headers.get("X-RateLimit-Reset", "")
    if re.fullmatch(r"[0-9]{1,12}", reset):
        return int(reset) - time.time()
    return 0


def has_rate_limit(error, delay):
    if error.code == 429 or delay:
        return True
    if error.headers.get("X-RateLimit-Remaining") == "0":
        return True
    return bool(error.fp and b"rate limit" in error.read(8192).lower())


def successful_response(response):
    if response.status != 200:
        response.close()
        raise GitHubError(response.status)
    return response


class GitHub:
    def __init__(self, token=None, opener=None, sleeper=time.sleep):
        self.token = token
        self.opener = opener or build_opener(NoRedirect()).open
        self.sleep = sleeper
        self.rate_limited_until = 0

    def open(self, path, *, binary=False, authenticated=False):
        if time.time() < self.rate_limited_until:
            raise SyncError("GitHub rate limit is active. Try again after the indicated wait.")
        return self.retry_request(API + path, binary, authenticated)

    def retry_request(self, url, binary, authenticated):
        for backoff in (1, 2):
            try:
                return self.follow_redirects(url, binary, authenticated)
            except RetryableError as exc:
                self.sleep(max(exc.delay, backoff))
        return self.follow_redirects(url, binary, authenticated)

    def headers(self, url, binary, authenticated):
        headers = {
            "User-Agent": "MFHome-download-sync",
            "Accept": "application/octet-stream" if binary else "application/vnd.github+json",
        }
        if urlsplit(url).hostname != "api.github.com":
            return headers
        headers["X-GitHub-Api-Version"] = "2022-11-28"
        if authenticated and self.token:
            headers["Authorization"] = authorization_header(self.token)
        return headers

    def follow_redirects(self, url, binary, authenticated):
        for _ in range(6):
            try:
                response = self.request(url, self.headers(url, binary, authenticated))
                return successful_response(response)
            except HTTPError as exc:
                url = self.redirect_after_error(url, exc, binary)
        raise SyncError("GitHub sent too many redirects")

    def redirect_after_error(self, url, response, binary):
        with response:
            if response.code not in REDIRECT_STATUSES:
                self.raise_http_error(response)
            return self.redirect(url, response.headers.get("Location"), binary)

    def request(self, url, headers):
        try:
            return self.opener(Request(url, headers=headers), timeout=30)
        except HTTPError:
            raise
        except NETWORK_ERRORS:
            raise RetryableError("GitHub connection failed or timed out") from None
        except ValueError:
            raise SyncError("GitHub request was malformed") from None

    def raise_http_error(self, response):
        delay = retry_after(response.headers.get("Retry-After"))
        self.check_rate_limit(response, delay)
        error = GitHubError(response.code)
        if response.code in TRANSIENT_STATUSES and delay <= 10:
            raise RetryableError(str(error), delay) from None
        raise error from None

    @staticmethod
    def redirect(url, location, binary):
        if not location:
            raise SyncError("GitHub redirect had no destination")
        new_url, target = parse_redirect(url, location)
        hosts = {"api.github.com"} | (ASSET_HOSTS if binary else set())
        if target.scheme != "https" or target.netloc not in hosts:
            raise SyncError("GitHub returned an unexpected download redirect")
        return new_url

    def check_rate_limit(self, error, delay):
        if error.code not in (403, 429):
            return
        if not has_rate_limit(error, delay):
            return
        if error.headers.get("X-RateLimit-Remaining") == "0":
            delay = max(delay, rate_limit_reset(error.headers))
        delay = max(60, delay)
        self.rate_limited_until = time.time() + delay
        raise SyncError(f"GitHub rate limit reached. Wait at least {int(delay + 0.999)} seconds before retrying.")

    def open_public_or_private(self, path):
        try:
            return self.open(path), False
        except GitHubError as exc:
            if exc.status != 404 or not self.token:
                raise
            return self.open(path, authenticated=True), True

    def latest_release(self, project):
        path = f"/repos/{project.repository}/releases"
        if project.include_prereleases:
            return self.latest_published_release(path)
        response, restricted = self.open_public_or_private(f"{path}/latest")
        return read_release(response), restricted

    def latest_published_release(self, path):
        page_path = f"{path}?per_page=100&page="
        response, restricted = self.open_public_or_private(f"{page_path}1")
        releases = self.release_pages(page_path, response, restricted)
        published = (release for release in releases if is_published(release))
        return max(published, key=publication_order, default=None), restricted

    def release_pages(self, page_path, response, restricted):
        for page in count(2):
            links = response.headers.get("Link", "")
            releases = read_release(response)
            if not isinstance(releases, list):
                raise SyncError("GitHub returned an invalid release list")
            yield from releases
            if 'rel="next"' not in links:
                return
            # Build the next request on api.github.com instead of following the supplied Link URL.
            response = self.open(f"{page_path}{page}", authenticated=restricted)

    def asset(self, project, metadata):
        return self.open(
            f"/repos/{project.repository}/releases/assets/{metadata['asset_id']}",
            binary=True, authenticated=metadata["restricted"],
        )


def parse_redirect(url, location):
    try:
        new_url = urljoin(url, location)
        return new_url, urlsplit(new_url)
    except ValueError:
        raise SyncError("GitHub returned a malformed redirect") from None


def read_release_body(response):
    try:
        with response:
            payload = response.read(16 * CHUNK_SIZE + 1)
    except NETWORK_ERRORS:
        raise SyncError("GitHub release metadata download was interrupted") from None
    if len(payload) > 16 * CHUNK_SIZE:
        raise SyncError("GitHub release metadata exceeds 16 MiB")
    return payload


def read_release(response):
    try:
        return json.loads(read_release_body(response))
    except (ValueError, RecursionError):
        raise SyncError("GitHub returned invalid release metadata") from None


def is_published(release):
    return isinstance(release, dict) and release.get("draft") is False


def publication_order(release):
    try:
        return timestamp(release.get("published_at"))
    except (ValueError, OverflowError):
        raise SyncError("GitHub returned an invalid release publication timestamp") from None


def validate_release(release):
    if release is None:
        raise SyncError("GitHub has no published releases")
    if not is_published(release):
        raise SyncError("GitHub did not return a published release")
    valid_fields = (
        positive_integer(release.get("id")),
        nonempty_text(release.get("tag_name")),
        isinstance(release.get("assets"), list),
        type(release.get("prerelease")) is bool,
    )
    if not all(valid_fields):
        raise SyncError("GitHub returned incomplete release metadata")


def matches_asset(asset, pattern):
    if not isinstance(asset, dict) or asset.get("state") != "uploaded":
        return False
    name = asset.get("name")
    if not isinstance(name, str) or not name.lower().endswith(".exe"):
        return False
    return not pattern or fnmatch.fnmatchcase(name.lower(), pattern.lower())


def matching_asset(assets, pattern):
    candidates = [asset for asset in assets if matches_asset(asset, pattern)]
    if len(candidates) != 1:
        raise SyncError(f"found {len(candidates)} matching uploaded .exe assets. Check the release and asset_pattern.")
    return candidates[0]


def validate_asset(asset):
    if not all((positive_integer(asset.get("id")), safe_component(asset["name"]), positive_integer(asset.get("size")))):
        raise SyncError("GitHub returned invalid installer metadata")
    try:
        timestamp(asset.get("updated_at"))
    except (ValueError, OverflowError):
        raise SyncError("GitHub returned an invalid asset modification timestamp") from None


def select_asset(project, release, restricted):
    validate_release(release)
    if release["prerelease"] and not project.include_prereleases:
        raise SyncError("GitHub did not return a stable release")
    asset = matching_asset(release["assets"], project.asset_pattern)
    validate_asset(asset)
    return {
        "repository": project.repository, "restricted": restricted, "version": release["tag_name"],
        "prerelease": release["prerelease"],
        "release_id": release["id"], "asset_id": asset["id"], "filename": asset["name"],
        "size": asset["size"], "asset_updated_at": asset["updated_at"],
        "asset_digest": asset_digest(asset.get("digest")),
    }


def asset_digest(value):
    if not value:
        return None
    if not isinstance(value, str) or not value.startswith("sha256:"):
        raise SyncError("GitHub returned an invalid asset SHA-256 digest")
    digest = value.removeprefix("sha256:").lower()
    if not SHA256.fullmatch(digest):
        raise SyncError("GitHub returned an invalid asset SHA-256 digest")
    return digest
