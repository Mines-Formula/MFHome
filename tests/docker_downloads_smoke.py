"""Seed inert installers, then verify a fresh MFHome container without external networking."""

import hashlib
import json
import os
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from download_catalog import Settings, load_state
from sync_downloads import GitHub, run_sync
from test_downloads import MANUAL, PROJECT, Response, installer, make_release


def seed():
    settings = Settings.from_env()
    manual = settings.downloads / MANUAL["path"]
    manual.parent.mkdir(parents=True)
    manual.write_bytes(installer(b"M"))
    settings.config.write_text(json.dumps({"downloads": [PROJECT, MANUAL]}), encoding="utf-8")
    binary = installer(b"G")

    def mock_github(request, timeout):
        if not request.get_header("Authorization"):
            raise HTTPError(request.full_url, 404, "", {}, None)
        if request.full_url.endswith("/latest"):
            return Response(json.dumps(make_release(binary, version="v2.5.0")).encode())
        return Response(binary)

    assert run_sync(settings, GitHub(token="fixture-token", opener=mock_github)) == 0
    assert load_state(settings)["tool"]["restricted"]


def verify():
    assert os.statvfs(Settings.from_env().data).f_flag & os.ST_RDONLY
    with subprocess.Popen([sys.executable, "app.py"]) as app:
        try:
            origin = "http://127.0.0.1"
            for _ in range(50):
                try:
                    with urlopen(origin, timeout=1) as home:
                        assert b'href="/downloads"' in home.read()
                    break
                except URLError:
                    time.sleep(0.1)
            else:
                raise RuntimeError("MFHome did not start")
            with urlopen(origin + "/downloads") as page:
                html = page.read()
                assert b"v2.5.0" in html and b"2.0 KiB" in html and b"Driver" in html
            for project, filename, expected in (
                ("tool", "Setup.EXE", installer(b"G")),
                ("driver", "Driver.exe", installer(b"M")),
            ):
                url = f"{origin}/downloads/{project}/download"
                with urlopen(url) as download:
                    assert download.url.startswith(origin)
                    assert download.headers["Content-Disposition"] == f"attachment; filename={filename}"
                    assert download.headers["Content-Length"] == str(len(expected))
                    assert hashlib.sha256(download.read()).digest() == hashlib.sha256(expected).digest()
                    artifact_url = download.url
                with urlopen(Request(artifact_url, method="HEAD")) as download:
                    assert download.headers["Content-Length"] == str(len(expected))
                    assert download.read() == b""
                with urlopen(Request(artifact_url, headers={"Range": "bytes=0-1"})) as download:
                    assert download.status == 206 and download.read() == b"MZ"
            print("Offline HTTP verification passed for private-repository and manual installers.", flush=True)
        finally:
            app.terminate()
            app.wait(timeout=5)


if __name__ == "__main__":
    {"seed": seed, "verify": verify}[sys.argv[1]]()
