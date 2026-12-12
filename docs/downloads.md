# MFHome Downloads

Flask reads the catalog, local state, and file metadata to render `/downloads`.
An independent Python command checks GitHub, verifies each installer, and publishes
it under a unique filename. It replaces the JSON state only after the file is ready.
The Flask container mounts the catalog and data read-only. It can render the page
and serve existing installers while GitHub or the Internet is unavailable.

```text
/srv/formula/MFHome/
    srcMFHome/config/downloads.json     administrator catalog
    scripts/sync_downloads.py         standalone updater
/srv/formula/mfhome-data/
    download_state.json               generated publication history
    .download-sync.lock               updater process lock
    downloads/
        github/<id>/<artifact>.exe    updater-managed installers
        manual/                       administrator-managed installers
```

## Add software

Edit `srcMFHome/config/downloads.json`. The checked-in catalog starts empty.
This example shows both source types. Replace the example repository with a Formula
repository you control and place the named local file on disk before using the entry.

```json
{
  "downloads": [
    {
      "id": "telemetry-tool",
      "name": "Telemetry Tool",
      "description": "View and export telemetry.",
      "github": "https://github.com/YourOrg/TelemetryTool",
      "asset_pattern": "*Setup-x64.exe",
      "include_prereleases": true
    },
    {
      "id": "can-driver",
      "name": "CAN Driver",
      "description": "Windows driver for the team's CAN adapter.",
      "path": "manual/CANDriver.msi",
      "version": "1.0.0"
    }
  ]
}
```

- Each entry needs a unique `id` and a `name`. IDs start with a lowercase letter
  or digit and use up to 64 lowercase letters, digits, hyphens, or underscores.
  Keep the ID stable to preserve the download URL. `description` is optional.
- GitHub projects use the latest stable release by default. Set
  `"include_prereleases": true` on a GitHub entry to use the most recently
  published release by publication date, including prereleases. MFHome labels
  prerelease installers on the page. Removing the option stops MFHome from
  serving that project's prerelease installers.
- The selected release needs an uploaded Windows PE executable. Drafts and
  generated source archives do not qualify. With a single uploaded `.exe`,
  omit `asset_pattern`. With several,
  specify a case-insensitive filename glob that matches exactly one, such as
  `*Setup-x64.exe` or `Installer-[0-9]*.exe`. The version comes from the release
  tag, and replacing an asset under the same tag can trigger an update.
- Place manual files in `downloads/manual/` under the data directory. Use a
  storage-relative path with forward slashes. The `github/` subtree is reserved
  for the updater, and directory traversal and symlinks are rejected. Local files
  use filesystem size and modification time and may specify a `version`. Replace
  live manual files by writing a new file alongside the old one and renaming it
  into place. Keep internal software out of the visible manual catalog.

Compose mounts the whole catalog directory, so atomic edits to the JSON are
picked up without a container restart. On fsaelinux, commit catalog changes for
deployment because the workflow resets its checkout. To manage the catalog
directly on the host, keep a separate directory such as
`/srv/formula/mfhome-catalog` with its own `downloads.json`. Set
`MFHOME_DOWNLOADS_CONFIG_HOST_DIR=/srv/formula/mfhome-catalog` in the MFHome
checkout's Compose `.env` and point the updater's `MFHOME_DOWNLOADS_CONFIG` at
`/srv/formula/mfhome-catalog/downloads.json`. Recreate the web container once to
apply the new mount. A new GitHub entry becomes available after its first
successful sync. A new local entry becomes available as soon as its file exists.

## Private GitHub repositories

MFHome has no application-wide login. The updater checks the latest release
anonymously first. For projects that opt into prereleases, it checks the
repository's release list instead. If the request returns 404, an optional
`MFHOME_DOWNLOADS_GITHUB_TOKEN` lets it try again. A release that requires that
token is marked restricted. Use a fine-grained token scoped to the intended
repositories with **Contents: Read-only** access and expose it only to the
updater. GitHub never receives the user's download request. [GitHub release asset API](https://docs.github.com/en/rest/releases/assets#get-a-release-asset)

If a public repository becomes private, keep the token configured so the next
sync can confirm the change and restrict its existing publications. To revoke
public access immediately, remove the project from the catalog before switching
repository visibility. An offline MFHome cannot discover an upstream access
change on its own.

Restricted listings and both their stable and version-specific URLs are
protected by HTTP Basic authentication. They are hidden and downloads return
404 if either `MFHOME_DOWNLOADS_USERNAME` or `MFHOME_DOWNLOADS_PASSWORD` is
missing. Set those values through the web service's protected Compose `.env`
or deployment environment, recreate the container, and distribute the sign-in
credentials only to the intended audience. Enable them only when clients reach
MFHome over HTTPS and cannot bypass that HTTPS boundary. The existing direct
HTTP service on port 80 does not meet that condition. Keep the web sign-in
password separate from the GitHub token. Use single-quoted Compose `.env`
values for literal passwords that contain characters such as `$`.

## Run and schedule synchronization

Run from the repository root with Python 3.12 or newer. The updater uses only
the Python standard library.

```bash
python3.12 scripts/sync_downloads.py
python3.12 scripts/sync_downloads.py --project telemetry-tool
python3.12 scripts/sync_downloads.py --dry-run
```

Dry run checks metadata and existing local files without writing state, taking
the writer lock, or downloading binaries. Configuration errors or failed GitHub
projects produce a nonzero exit status after the run processes other entries.
The lock prevents concurrent writers, and a rate-limit response can defer GitHub
checks across scheduled runs. [GitHub REST API rate limits](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api)

### Production setup on fsaelinux

After merging and updating the production checkout, run these commands on
fsaelinux as the account that will own the updater's cron job. Use an account
with access to the checkout and permission to manage the MFHome Compose
service. The current workflow selects the same persistent host directory on
every production deployment.

```bash
cd /srv/formula/MFHome
sudo install -d -m 0750 -o "$(id -un)" -g "$(id -gn)" \
  /srv/formula/mfhome-data /srv/formula/mfhome-data/downloads
sudo install -d -m 0755 /srv/formula/mfhome-data/downloads/manual

MFHOME_DOWNLOADS_HOST_DIR=/srv/formula/mfhome-data docker compose config --quiet
MFHOME_DOWNLOADS_HOST_DIR=/srv/formula/mfhome-data docker compose up -d --build

export MFHOME_DOWNLOADS_DATA_DIR=/srv/formula/mfhome-data
python3.12 scripts/sync_downloads.py --dry-run
python3.12 scripts/sync_downloads.py
```

If you need private GitHub access or an external catalog, create an updater-owned
environment file before the manual sync and export its contents. Set only the
required variables in it, using shell quoting. For an external catalog include
`MFHOME_DOWNLOADS_CONFIG=/srv/formula/mfhome-catalog/downloads.json`.

```bash
install -d -m 0700 "$HOME/.config/mfhome"
install -m 0600 /dev/null "$HOME/.config/mfhome/sync.env"  # first-time creation only
${EDITOR:-vi} "$HOME/.config/mfhome/sync.env"
set -a
. "$HOME/.config/mfhome/sync.env"
set +a
```

Find the installed Python path with `command -v python3.12`. Use
`crontab -e` as the updater account and add the following entry, substituting
that path if needed. This runs every 15 minutes without starting a scheduler
in Flask. The optional environment file can also set
`MFHOME_DOWNLOADS_RETENTION`.

```cron
*/15 * * * * cd /srv/formula/MFHome && { umask 027; export MFHOME_DOWNLOADS_DATA_DIR=/srv/formula/mfhome-data; set -a; if [ -f "$HOME/.config/mfhome/sync.env" ]; then . "$HOME/.config/mfhome/sync.env" || exit 1; fi; set +a; /usr/bin/python3.12 scripts/sync_downloads.py; } >> /srv/formula/mfhome-data/sync.log 2>&1
```

The current production workflow uses `/srv/formula/MFHome/docker-compose.yml`.
The checked-in ThePipeline Compose file defines its own service only, so this
deployment needs no ThePipeline changes. If a host override instead defines
MFHome in `/srv/formula/ThePipeline/docker-compose.yml`, add these lines to
its **MFHome service** alongside its existing environment and mounts. Keep
the updater cron job on the host.

```yaml
environment:
  MFHOME_DOWNLOADS_CONFIG: /mfhome-config/downloads.json
  MFHOME_DOWNLOADS_DATA_DIR: /mfhome-data
  MFHOME_DOWNLOADS_USERNAME: ${MFHOME_DOWNLOADS_USERNAME:-}
  MFHOME_DOWNLOADS_PASSWORD: ${MFHOME_DOWNLOADS_PASSWORD:-}
volumes:
  - /srv/formula/MFHome/srcMFHome/config:/mfhome-config:ro
  - /srv/formula/mfhome-data:/mfhome-data:ro
```

Local Compose defaults to the ignored `./mfhome-data` directory. Override it
with `MFHOME_DOWNLOADS_HOST_DIR`, and point native updater invocations at
that same directory via `MFHOME_DOWNLOADS_DATA_DIR`. Production and development
use separate checkouts and should always use separate data directories.

## Troubleshooting and rollback

- Check the schedule log, then run `--dry-run --project <id>`. A project can be
  unavailable if the catalog is invalid, its manual file is missing, or it has
  no valid publication for its configured repository. If authentication is
  missing for a restricted installer, use the Downloads sign-in link after
  the site administrator has configured HTTPS and credentials.
- If a GitHub update fails, the last working installer stays available.
  Check that the release is allowed by the project's release policy, the asset
  pattern matches exactly one uploaded `.exe`, and the updater can reach GitHub. A size or digest error
  can also mean the asset was replaced during the run. Retry after GitHub's
  stated wait when rate limited.
- The default retention is two successful publications per project. Override
  it with `MFHOME_DOWNLOADS_RETENTION` in the updater environment. Pruning runs
  after a successful new publication and removes only retired files recorded
  for that project and source. A previously returned version-specific URL
  remains usable while its publication is retained.
- To roll the stable link back to known-good bytes, publish the approved
  previous executable as a new latest stable release in the same source
  repository and run the updater for that project. Leaving the source unchanged
  keeps its access policy in effect. For manual software, restore the known-good
  file and update its configured version if needed.
- Keep backups of the data directory. Removing a catalog entry or changing
  its repository makes the old source unavailable immediately. Publications
  from removed sources, or temporary files left by an abrupt process kill,
  can remain on disk. To reclaim that space, stop synchronization, back up the
  directory, and remove only unreferenced files under `downloads/github/`.
  State is generated automatically and should never be edited by hand.
