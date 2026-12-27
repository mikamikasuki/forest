"""Workspace files opened in a tab must not act as the FOREST application."""

import pytest


@pytest.fixture
def api():
    from fastapi.testclient import TestClient
    from services.api.db import migrate
    from services.api.main import app

    migrate()
    with TestClient(app) as client:
        yield client


def download(api, name, content):
    project = api.post("/api/projects", json={"name": "Downloaded documents"}).json()
    base = f"/api/projects/{project['id']}"
    uploaded = api.post(f"{base}/upload", files={"file": (name, content)})
    assert uploaded.status_code == 200, uploaded.text
    response = api.get(f"{base}/download", params={"path": uploaded.json()["path"]})
    assert response.status_code == 200, response.text
    assert response.content == content
    assert response.headers["content-disposition"].startswith("inline")
    return response


@pytest.mark.parametrize("name, media_type", [
    ("report.html", "text/html"),
    ("report.HTM", "text/html"),
    ("report.xhtml", "application/xhtml+xml"),
    ("plot.svg", "image/svg+xml"),
    ("notes.txt", "text/plain"),
])
def test_a_downloaded_document_cannot_run_scripts_as_the_application(api, name, media_type):
    response = download(api, name, b"<script>fetch('/api/projects')</script>")

    assert response.headers["content-type"].split(";")[0] == media_type
    directives = [part.split() for part in response.headers["content-security-policy"].split(";")]
    # An empty sandbox allows neither scripts nor the application's origin.
    assert ["sandbox"] in directives
    assert ["default-src", "'none'"] in directives
    assert not any(directive[0].startswith("script-src") for directive in directives)


def test_a_downloaded_pdf_stays_open_to_the_browsers_viewer(api):
    response = download(api, "paper.pdf", b"%PDF-1.4\n%%EOF\n")

    assert response.headers["content-type"] == "application/pdf"
    assert "content-security-policy" not in response.headers
