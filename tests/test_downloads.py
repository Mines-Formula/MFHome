import copy
import hashlib
import io
import json
import os
import socket
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from app import app
from download_catalog import Settings, load_catalog, load_state
from sync_downloads import GitHub, SyncError, SyncOptions, run_sync, sync_lock


def installer(marker=b"A"):
    # An inert fixture with a PE signature and executable COFF flags, no code.
    data = bytearray(2048)
    data[:2] = b"MZ"
    struct.pack_into("<I", data, 60, 64)
    struct.pack_into("<4sHHIIIHHH", data, 64, b"PE\0\0", 0x8664, 1, 0, 0, 0, 112, 2, 0x20B)
    data[-1:] = marker
    return bytes(data)


PROJECT = {"id": "tool", "name": "Team Tool", "github": "https://github.com/Team/Tool"}
MANUAL = {"id": "driver", "name": "Driver", "path": "manual/Driver.exe", "version": "1.0"}


def make_release(data, version="v1", release_id=1, asset_id=42):
    return {
        "id": release_id, "tag_name": version, "draft": False, "prerelease": False,
        "assets": [{
            "id": asset_id, "name": "Setup.EXE", "state": "uploaded", "size": len(data),
            "updated_at": "2026-12-12T15:00:00Z",
            "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
        }],
    }


class Response(io.BytesIO):
    status = 200
    headers = {}


class DownloadsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.settings = Settings(root / "downloads.json", root / "data")
        env = patch.dict(os.environ, {
            "MFHOME_DOWNLOADS_CONFIG": str(self.settings.config),
            "MFHOME_DOWNLOADS_DATA_DIR": str(self.settings.data),
        })
        env.start()
        self.addCleanup(env.stop)
        self.config(PROJECT, MANUAL)
        self.data = installer()
        self.release = make_release(self.data)
        self.requests = []
        self.github = GitHub(opener=self.open, sleeper=lambda _: None)
        self.client = app.test_client()

    def config(self, *projects):
        self.settings.config.write_text(json.dumps({"downloads": projects}), encoding="utf-8")

    def open(self, request, timeout):
        self.requests.append(request)
        if request.full_url.endswith("/releases/latest"):
            return Response(json.dumps(self.release).encode())
        return Response(self.data)

    def sync(self, **options):
        return run_sync(self.settings, self.github, SyncOptions(**options))

    def state(self):
        return load_state(self.settings)

    def publications(self):
        return self.state()["tool"]["publications"]

    def download(self, suffix="", **options):
        return self.client.get("/downloads/tool/download" + suffix, follow_redirects=True, buffered=True, **options)

    def test_config_validation_isolated(self):
        self.config(PROJECT, copy.copy(PROJECT), MANUAL,
                    dict(PROJECT, id="both", path="x.exe"),
                    dict(PROJECT, id="../escape"),
                    dict(PROJECT, id="invalid-pattern", asset_pattern="*[.exe"),
                    dict(PROJECT, id="invalid-url", github="https://user:secret@github.com/Team/Tool"),
                    dict(PROJECT, id="escape", path="../x.exe", github=None))
        with self.assertLogs(level="ERROR") as logs:
            projects, errors = load_catalog(self.settings)
        self.assertEqual(set(projects), {"driver"})
        self.assertEqual(errors, 7)
        self.assertNotIn("secret", str(logs.output))
        self.config(PROJECT, MANUAL)
        projects, errors = load_catalog(self.settings)
        self.assertEqual(errors, 0)
        self.assertEqual(projects["tool"].repository, "team/tool")
        self.assertEqual(projects["driver"].path, "manual/Driver.exe")

    def test_initial_sync_and_unchanged_asset(self):
        self.assertEqual(self.sync(), 0)
        self.assertEqual(len(self.requests), 2)
        current = self.publications()[0]
        self.assertEqual(current["version"], "v1")
        response = self.download()
        self.addCleanup(response.close)
        self.assertEqual(response.data, self.data)
        self.assertEqual(hashlib.sha256(response.data).hexdigest(), current["sha256"])
        self.assertEqual(self.sync(), 0)
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(self.publications()[0], current)

    def test_prerelease_option_requires_a_github_source_and_boolean(self):
        self.config(
            dict(PROJECT, include_prereleases=True),
            dict(PROJECT, id="bad-flag", include_prereleases="true"),
            dict(MANUAL, include_prereleases=False),
        )
        with self.assertLogs(level="ERROR"):
            projects, errors = load_catalog(self.settings)
        self.assertEqual(errors, 2)
        self.assertEqual(set(projects), {"tool"})
        self.assertTrue(projects["tool"].include_prereleases)

    def test_prerelease_opt_in_selects_newest_publication_across_pages(self):
        stable = dict(make_release(self.data, "v1"), published_at="2026-12-01T00:00:00Z")
        preview = dict(make_release(self.data, "v2-beta", 2, 43), prerelease=True, published_at="2026-12-02T00:00:00Z")
        draft = dict(preview, id=3, tag_name="v3-draft", draft=True, published_at=None)
        self.config(dict(PROJECT, include_prereleases=True))

        def open_releases(request, timeout):
            url = request.full_url
            if url.endswith("page=1"):
                response = Response(json.dumps([draft, stable]).encode())
                response.headers = {"Link": '<https://example.invalid/untrusted>; rel="next"'}
                return response
            if url.endswith("page=2"):
                self.assertTrue(url.startswith("https://api.github.com/repos/team/tool/releases?"))
                return Response(json.dumps([preview]).encode())
            self.assertTrue(url.endswith("/releases/assets/43"))
            return self.open(request, timeout)

        self.github = GitHub(opener=open_releases)
        self.assertEqual(self.sync(dry_run=True), 0)
        self.assertFalse(self.settings.state.exists())
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.publications()[0]["version"], "v2-beta")
        self.assertTrue(self.publications()[0]["prerelease"])
        self.assertIn(b"Prerelease", self.client.get("/downloads").data)
        self.assertEqual(self.download().data, self.data)
        direct_url = self.client.get("/downloads/tool/download").location
        self.config(PROJECT)
        self.assertEqual(self.client.get(direct_url).status_code, 404)
        self.assertEqual(self.download().status_code, 404)

    def test_private_prerelease_is_synced_with_github_token_and_served_locally(self):
        preview = dict(self.release, prerelease=True, published_at="2026-12-02T00:00:00Z")
        self.config(dict(PROJECT, include_prereleases=True))

        def open_private(request, timeout):
            url = request.full_url
            if not request.get_header("Authorization"):
                raise HTTPError(url, 404, "", {}, None)
            if "/releases?" in url:
                return Response(json.dumps([preview]).encode())
            self.assertTrue(url.endswith("/releases/assets/42"))
            return Response(self.data)

        self.github = GitHub(token="test-secret", opener=open_private)
        self.assertEqual(self.sync(), 0)
        self.assertTrue(self.state()["tool"]["restricted"])
        with patch.object(socket.socket, "connect", side_effect=AssertionError("offline")):
            self.assertIn(b"Prerelease", self.client.get("/downloads").data)
            self.assertEqual(self.download().data, self.data)

    def test_new_release_and_replacement_within_release(self):
        self.assertEqual(self.sync(), 0)
        v1 = self.client.get("/downloads/tool/download").location
        self.data = installer(b"B")
        self.release = make_release(self.data, "v2", 2, 43)
        self.assertEqual(self.sync(), 0)
        v2 = self.client.get("/downloads/tool/download").location
        self.assertNotEqual(v1, v2)
        self.data = installer(b"C")
        self.release = make_release(self.data, "v2", 2, 44)
        self.assertEqual(self.sync(), 0)
        self.assertEqual([item["asset_id"] for item in self.publications()], [44, 43])
        self.assertEqual(self.client.get(v1).status_code, 404)
        self.assertEqual(self.client.get(v2, headers={"Range": "bytes=2047-"}, buffered=True).data, b"B")
        self.assertEqual(self.download().data, self.data)

    def test_asset_selection_and_failed_releases(self):
        self.assertEqual(self.sync(), 0)
        previous = self.state()
        release = make_release(self.data, "v2", 2, 43)
        release["assets"].append(dict(release["assets"][0], id=44, name="Other.exe"))
        self.release = release
        self.assertEqual(self.sync(), 1)
        self.config(dict(PROJECT, asset_pattern="[Ss]etup*.exe"))
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.publications()[0]["asset_id"], 43)
        published = self.state()
        for change in ({"assets": []}, {"prerelease": True}, {"draft": True}):
            with self.subTest(change=change):
                self.release = dict(release, **change)
                self.assertEqual(self.sync(), 1)
                self.assertEqual(self.state(), published)
        self.assertEqual(previous["tool"]["publications"][0], self.publications()[1])

    def test_bad_binaries_preserve_previous_publication(self):
        self.assertEqual(self.sync(), 0)
        previous = self.state()
        first = self.data
        bad_html = b"<html>error</html>"
        cases = [
            (first[:-1], make_release(first, "v2", 2, 43)),
            (installer(b"B"), make_release(first, "v2", 2, 43)),
            (bad_html, make_release(bad_html, "v2", 2, 43)),
            (b"", make_release(b"", "v2", 2, 43)),
        ]
        for self.data, self.release in cases:
            with self.subTest(size=len(self.data)):
                self.assertEqual(self.sync(), 1)
                self.assertEqual(self.state(), previous)
                self.assertEqual(self.download().data, first)
                self.assertEqual(len(list(self.settings.downloads.rglob("*.*"))), 1)

    def test_interrupted_download_and_state_write(self):
        self.assertEqual(self.sync(), 0)
        previous = self.state()
        original = self.data
        self.data = installer(b"B")
        self.release = make_release(self.data, "v2", 2, 43)

        class Interrupted(Response):
            def read(self, *args):
                raise ConnectionResetError()

        def open_interrupted(request, timeout):
            if request.full_url.endswith("/releases/latest"):
                return self.open(request, timeout)
            return Interrupted()

        with patch.object(self.github, "opener", open_interrupted):
            self.assertEqual(self.sync(), 1)
        with patch("sync_downloads.write_state", side_effect=OSError("disk full")):
            self.assertEqual(self.sync(), 1)
        self.assertEqual(self.state(), previous)
        self.assertEqual(self.download().data, original)
        self.assertEqual(len(list(self.settings.downloads.rglob("*.*"))), 1)

    def test_published_file_precedes_atomic_state_switch(self):
        from sync_downloads import write_state

        self.assertEqual(self.sync(), 0)
        original = self.data
        self.data = installer(b"B")
        self.release = make_release(self.data, "v2", 2, 43)
        observed = []

        def observe_write(settings, updated):
            with patch("sync_downloads.os.replace", side_effect=observe_replace):
                return write_state(settings, updated)

        replace = os.replace

        def observe_replace(temporary, destination):
            self.assertEqual(destination, self.settings.state)
            self.assertEqual(Path(temporary).parent, self.settings.state.parent)
            self.assertEqual(self.download().data, original)
            record = json.loads(Path(temporary).read_text())["tool"]["publications"][0]
            binary = self.settings.downloads / "github" / "tool" / (record["artifact"] + ".exe")
            self.assertEqual(binary.read_bytes(), self.data)
            self.assertEqual(self.client.get(f"/downloads/tool/download/{record['artifact']}").status_code, 404)
            observed.append(destination)
            return replace(temporary, destination)

        with patch("sync_downloads.write_state", side_effect=observe_write):
            self.assertEqual(self.sync(), 0)
        self.assertEqual(observed, [self.settings.state])
        self.assertEqual(self.download().data, self.data)

    def test_one_failed_repository_does_not_prevent_other_updates(self):
        self.config(PROJECT, dict(PROJECT, id="other", github="https://github.com/Team/Other"))

        def sometimes_fail(request, timeout):
            if "/team/tool/" in request.full_url:
                raise HTTPError(request.full_url, 503, "", {}, None)
            return self.open(request, timeout)

        self.github = GitHub(opener=sometimes_fail, sleeper=lambda _: None)
        self.assertEqual(self.sync(), 1)
        self.assertEqual(set(self.state()), {"other"})

    def test_dry_run_and_missing_or_corrupt_binary(self):
        self.assertEqual(self.sync(dry_run=True), 0)
        self.assertEqual(len(self.requests), 1)
        self.assertFalse(self.settings.data.exists())
        self.assertEqual(self.sync(), 0)
        artifact = next(self.settings.downloads.rglob("*.exe"))
        artifact.write_bytes(installer(b"C"))
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.download().data, self.data)
        for artifact in self.settings.downloads.rglob("*.exe"):
            artifact.unlink()
        self.assertEqual(self.download().status_code, 404)
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.download().data, self.data)

    def test_repair_retains_the_last_working_installer(self):
        self.assertEqual(self.sync(), 0)
        first = self.publications()[0]
        self.data = installer(b"B")
        self.release = make_release(self.data, "v2", 2, 43)
        self.assertEqual(self.sync(), 0)
        damaged = self.publications()[0]["artifact"]
        path = self.settings.downloads / "github" / "tool" / (damaged + ".exe")
        path.write_bytes(installer(b"C"))
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.publications()[1], first)
        self.assertFalse(path.exists())
        self.assertEqual(self.download().data, self.data)

    def test_sync_lock(self):
        with sync_lock(self.settings):
            with self.assertRaises(SyncError):
                with sync_lock(self.settings):
                    self.fail("a second writer acquired the lock")
        self.assertEqual(self.sync(), 0)

    def test_local_files_and_missing_state(self):
        self.config(MANUAL)
        self.assertIn(b"Unavailable", self.client.get("/downloads").data)
        self.assertEqual(self.client.get("/downloads/driver/download").status_code, 404)
        path = self.settings.downloads / MANUAL["path"]
        path.parent.mkdir(parents=True)
        path.write_bytes(self.data)
        before = path.stat()
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.requests, [])
        self.assertEqual(path.read_bytes(), self.data)
        self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertFalse(self.settings.state.exists())
        response = self.client.get("/downloads/driver/download")
        self.addCleanup(response.close)
        self.assertEqual(response.data, self.data)
        self.assertEqual(response.headers["Content-Disposition"], "attachment; filename=Driver.exe")

    def test_home_and_downloads_share_site_navigation(self):
        for url, active, inactive in (("/", "/", "/downloads"), ("/downloads", "/downloads", "/")):
            with self.subTest(url=url):
                html = self.client.get(url).data
                self.assertIn(b'aria-label="Main navigation"', html)
                self.assertIn(f'href="{active}" aria-current="page"'.encode(), html)
                self.assertIn(f'href="{inactive}"'.encode(), html)
                self.assertEqual(html.count(b'aria-current="page"'), 1)

    def test_offline_display_download_head_range_and_home(self):
        self.assertEqual(self.sync(), 0)
        with patch.object(socket.socket, "connect", side_effect=AssertionError("offline")):
            home = self.client.get("/")
            self.assertIn(b"Additional DevOps tools", home.data)
            self.assertIn(b'href="/downloads"', home.data)
            page = self.client.get("/downloads")
            self.assertIn(b"Team Tool", page.data)
            self.assertIn(b"v1", page.data)
            self.assertIn(b"2.0 KiB", page.data)
            self.assertIn(b"Unavailable", page.data)
            binary = self.download()
            self.assertEqual(binary.content_type, "application/octet-stream")
            self.assertEqual(binary.headers["Content-Length"], str(len(self.data)))
            self.assertEqual(binary.headers["Content-Disposition"], "attachment; filename=Setup.EXE")
            self.assertEqual(binary.data, self.data)
            head = self.client.head("/downloads/tool/download", follow_redirects=True, buffered=True)
            self.assertEqual(head.headers["Content-Length"], str(len(self.data)))
            self.assertEqual(head.data, b"")
            ranged = self.download(headers={"Range": "bytes=0-1"})
            self.assertEqual(ranged.status_code, 206)
            self.assertEqual(ranged.data, b"MZ")
            for url in ("/downloads/tool/download/../../download_state.json",
                        "/downloads/unknown/download", "/downloads/tool/download/staging.exe"):
                self.assertEqual(self.client.get(url).status_code, 404)

    def test_stale_download_keeps_catalog_navigation_and_404_status(self):
        self.assertEqual(self.sync(), 0)
        response = self.client.get("/downloads/tool/download/" + "0" * 32)
        self.assertEqual(response.status_code, 404)
        self.assertIn(b"Back to Downloads", response.data)
        self.assertIn(b'href="/downloads" aria-current="page"', response.data)
        self.assertTrue(response.cache_control.no_store)

    def test_catalog_labels_windows_and_github_sync_date(self):
        self.assertEqual(self.sync(), 0)
        page = self.client.get("/downloads").data
        self.assertIn(b"Download for Windows", page)
        self.assertIn(b"Synced to MFHome", page)

    def test_malformed_or_stale_state_is_unavailable(self):
        self.assertEqual(self.sync(), 0)
        self.config(dict(PROJECT, github="https://github.com/Team/Other"), MANUAL)
        self.assertEqual(self.download().status_code, 404)
        self.config(PROJECT, MANUAL)
        for invalid in ("", "{", "[]", '{"tool": [{"repository": "team/tool"}]}'):
            self.settings.state.write_text(invalid, encoding="utf-8")
            self.assertIn(b"Unavailable", self.client.get("/downloads").data)
            self.assertEqual(self.download().status_code, 404)

    def test_symlink_escape(self):
        self.config(MANUAL, dict(MANUAL, id="escape", path="../outside.exe"))
        target = self.settings.data / "outside.exe"
        target.parent.mkdir()
        target.write_bytes(self.data)
        path = self.settings.downloads / MANUAL["path"]
        path.parent.mkdir(parents=True)
        try:
            path.symlink_to(target)
        except OSError as exc:
            self.skipTest(str(exc))
        self.assertEqual(self.client.get("/downloads/escape/download").status_code, 404)
        self.assertEqual(self.client.get("/downloads/driver/download").status_code, 404)
        path.unlink()
        path.parent.rmdir()
        external = target.parent / "external"
        external.mkdir()
        (external / path.name).write_bytes(self.data)
        path.parent.symlink_to(external, target_is_directory=True)
        self.assertEqual(self.client.get("/downloads/driver/download").status_code, 404)

    def test_private_release_requires_auth_and_strips_token_on_redirect(self):
        def open_private(request, timeout):
            self.requests.append(request)
            url = request.full_url
            if url.endswith("/releases/latest"):
                if not request.get_header("Authorization"):
                    raise HTTPError(url, 404, "", {}, None)
                return Response(json.dumps(self.release).encode())
            if "/releases/assets/" in url:
                self.assertEqual(request.get_header("Authorization"), "Bearer test-secret")
                raise HTTPError(url, 302, "", {"Location": "https://release-assets.githubusercontent.com/blob"}, None)
            self.assertIsNone(request.get_header("Authorization"))
            return Response(self.data)

        self.github = GitHub(token="test-secret", opener=open_private)
        self.assertEqual(self.sync(), 0)
        self.assertNotIn("test-secret", self.settings.state.read_text())
        self.assertIn(b"Team Tool", self.client.get("/downloads").data)
        self.assertEqual(self.download().data, self.data)

    def test_all_synced_private_projects_are_available_without_web_sign_in(self):
        restricted = dict(PROJECT, id="other", name="Other Private Tool")
        self.config(PROJECT, restricted)

        def open_private(request, timeout):
            if not request.get_header("Authorization"):
                raise HTTPError(request.full_url, 404, "", {}, None)
            return self.open(request, timeout)

        self.github = GitHub(token="test-secret", opener=open_private)
        self.assertEqual(self.sync(), 0)

        page = self.client.get("/downloads")
        self.assertIn(b"Team Tool", page.data)
        self.assertIn(b"Other Private Tool", page.data)
        self.assertNotIn(b"Sign in", page.data)
        self.assertEqual(self.client.get("/downloads/sign-in").status_code, 404)
        self.assertEqual(self.download().data, self.data)
        direct_url = self.client.get("/downloads/tool/download").location
        response = self.client.get(direct_url, buffered=True)
        self.assertEqual(response.data, self.data)
        other = self.client.get("/downloads/other/download", follow_redirects=True, buffered=True)
        self.assertEqual(other.data, self.data)
        self.assertTrue(self.state()["tool"]["restricted"])

    def test_invalid_github_token_is_not_logged(self):
        def mock_open(request, timeout):
            if request.get_header("Authorization"):
                raise ValueError(f"Invalid header {request.get_header('Authorization')!r}")
            raise HTTPError(request.full_url, 404, "", {}, None)

        self.github = GitHub(token="sentinel-secret\r\n", opener=mock_open)
        with self.assertLogs(level="ERROR") as logs:
            self.assertEqual(self.sync(), 1)
        self.assertNotIn("sentinel-secret", str(logs.output))

    def test_private_transition_preserves_existing_installer_when_new_release_is_invalid(self):
        self.assertEqual(self.sync(), 0)
        previous = self.publications()
        old_url = self.client.get("/downloads/tool/download").location
        self.release = dict(self.release, assets=[])

        def open_private(request, timeout):
            if not request.get_header("Authorization"):
                raise HTTPError(request.full_url, 404, "", {}, None)
            return self.open(request, timeout)

        self.github = GitHub(token="test-secret", opener=open_private)
        self.assertEqual(self.sync(), 1)
        self.assertEqual(self.publications(), previous)
        self.assertIn(b"Team Tool", self.client.get("/downloads").data)
        self.assertTrue(self.state()["tool"]["restricted"])
        self.assertEqual(self.client.get(old_url, buffered=True).data, self.data)
        self.assertEqual(self.download().data, self.data)

    def test_auth_rate_limit_and_outage(self):
        self.assertEqual(self.sync(), 0)
        previous = self.state()
        self.config(PROJECT, dict(PROJECT, id="other"))
        for status, headers, expected in ((401, {}, 2), (429, {"Retry-After": "900"}, 1), (503, {}, 6)):
            with self.subTest(status=status):
                calls = []

                def fail(request, timeout):
                    calls.append(request)
                    raise HTTPError(request.full_url, status, "", headers, None)

                self.github = GitHub(opener=fail, sleeper=lambda _: None)
                self.assertEqual(self.sync(), 1)
                self.assertEqual(len(calls), expected)
                self.assertEqual(self.state()["tool"], previous["tool"])
                if status == 429:
                    self.assertEqual(len(calls), 1)
                    self.github = GitHub(opener=fail, sleeper=lambda _: None)
                    self.assertEqual(self.sync(dry_run=True), 1)
                    self.assertEqual(len(calls), 1)
                    # Move time forward so the later outage case is independent.
                    wait_until = self.state()["_github_retry_at"]
                    with patch("sync_downloads.time.time", return_value=wait_until + 1):
                        self.assertEqual(self.sync(), 1)
                    self.settings.state.write_text(json.dumps(previous), encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
