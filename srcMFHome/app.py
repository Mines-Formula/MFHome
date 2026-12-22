from flask import Flask, redirect, render_template, request, send_file, url_for

from download_catalog import (
    ARTIFACT, Settings, load_catalog, load_state, local_installer, project_records,
)

app = Flask(__name__)

@app.route('/')
def home():
    return render_template('index.html')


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
    listings = [
        (project, current_installer(settings, project, project_records(state, project)))
        for project in projects.values()
    ]
    return render_template("downloads.html", listings=listings)


def current_installer(settings, project, records):
    if project.path:
        return local_installer(settings, project)
    for record in records:
        installer = local_installer(settings, project, record)
        if installer:
            return installer
    return None


def unavailable_download():
    return render_template("downloads.html", unavailable_link=True), 404


@app.get("/downloads/<project_id>/download")
@app.get("/downloads/<project_id>/download/<artifact>")
def download_installer(project_id, artifact=None):
    settings = Settings.from_env()
    projects, _ = load_catalog(settings)
    project = projects.get(project_id)
    if not project or (artifact and (not project.repository or not ARTIFACT.fullmatch(artifact))):
        return unavailable_download()
    state = load_state(settings) if project.repository else {}
    records = project_records(state, project)
    record = next((item for item in records if item["artifact"] == artifact), None)
    if artifact and record is None:
        return unavailable_download()
    installer = (local_installer(settings, project, record) if artifact
                 else current_installer(settings, project, records))
    if not installer:
        return unavailable_download()
    if installer.artifact and not artifact:
        return redirect(url_for("download_installer", project_id=project_id, artifact=installer.artifact))
    try:
        return send_file(
            installer.path.absolute(), as_attachment=True, download_name=installer.filename,
            mimetype="application/octet-stream", conditional=True, etag=installer.sha256 or True,
        )
    except OSError:
        return unavailable_download()


if __name__ == '__main__':
    app.run(host="0.0.0.0", port=80)
