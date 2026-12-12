import hmac
import os

from flask import Flask, Response, abort, redirect, render_template, request, send_file, url_for

from download_catalog import (
    ARTIFACT, Settings, load_catalog, load_state, local_installer, project_records, project_state,
)

app = Flask(__name__)

@app.route('/')
def home():
    return render_template('index.html')


def downloads_credentials():
    return os.environ.get("MFHOME_DOWNLOADS_USERNAME"), os.environ.get("MFHOME_DOWNLOADS_PASSWORD")


def authenticated():
    username, password = downloads_credentials()
    auth = request.authorization
    if not (username and password and auth and auth.type == "basic" and auth.username and auth.password):
        return False
    valid_user = hmac.compare_digest(auth.username.encode(), username.encode())
    valid_password = hmac.compare_digest(auth.password.encode(), password.encode())
    return valid_user and valid_password


def challenge():
    return Response(status=401, headers={"WWW-Authenticate": 'Basic realm="MFHome Downloads", charset="UTF-8"'})


@app.after_request
def prevent_download_caching(response):
    if request.path == "/downloads" or request.path.startswith("/downloads/"):
        response.cache_control.no_store = True
    return response


@app.template_filter("installer_size")
def installer_size(size):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB", "EiB"):
        if size < 1024 or unit == "EiB":
            return f"{size} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


@app.get("/downloads")
def downloads():
    settings = Settings.from_env()
    projects, _ = load_catalog(settings)
    state = load_state(settings)
    authorized = authenticated()
    listings = []
    for project in projects.values():
        records = project_records(state, project) if project.repository else []
        if not authorized and project_state(state, project).get("restricted"):
            continue
        installer = current_installer(settings, project, records, authorized)
        listings.append((project, installer))
    return render_template(
        "downloads.html", listings=listings,
        show_sign_in=all(downloads_credentials()) and not authorized,
    )


def current_installer(settings, project, records, authorized):
    if project.path:
        return local_installer(settings, project)
    for record in records:
        if authorized or not record["restricted"]:
            installer = local_installer(settings, project, record)
            if installer:
                return installer
    return None


@app.get("/downloads/sign-in")
def downloads_sign_in():
    if not all(downloads_credentials()):
        abort(404)
    if not authenticated():
        return challenge()
    return redirect(url_for("downloads"))


@app.get("/downloads/<project_id>/download")
@app.get("/downloads/<project_id>/download/<artifact>")
def download_installer(project_id, artifact=None):
    settings = Settings.from_env()
    projects, _ = load_catalog(settings)
    project = projects.get(project_id)
    if not project or (artifact and (not project.repository or not ARTIFACT.fullmatch(artifact))):
        abort(404)
    state = load_state(settings) if project.repository else {}
    records = project_records(state, project)
    record = next((item for item in records if item["artifact"] == artifact), None)
    if artifact and record is None:
        abort(404)
    authorized = authenticated()
    if not authorized and (project_state(state, project).get("restricted") or (record and record["restricted"])):
        if not all(downloads_credentials()):
            abort(404)
        return challenge()
    installer = (local_installer(settings, project, record) if artifact
                 else current_installer(settings, project, records, authorized))
    if not installer:
        abort(404)
    if installer.artifact and not artifact:
        return redirect(url_for("download_installer", project_id=project_id, artifact=installer.artifact))
    try:
        return send_file(
            installer.path.absolute(), as_attachment=True, download_name=installer.filename,
            mimetype="application/octet-stream", conditional=True, etag=installer.sha256 or True,
        )
    except OSError:
        abort(404)


if __name__ == '__main__':
    app.run(host="0.0.0.0", port=80)
