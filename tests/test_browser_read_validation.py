"""Regression coverage for POST /api/browser/read request validation (issue #326).

The endpoint reads an arbitrary public URL through the browser/literature layer.
Missing, blank, or wrong-type ``project_id`` or ``url`` values must be rejected
with a structured, non-retryable 422 that names the offending field *before* any
browser or network work happens. A well-formed but nonexistent project stays a
404, and a valid request still saves the page through the existing path.

Scope note: this file covers missing, blank, and wrong-type ``project_id`` or
``url`` values plus wrong-type values for the optional boolean ``screenshot``
field. Syntactically malformed nonempty URLs (e.g. invalid schemes or
unparseable strings) and SSRF-shaped inputs are out of scope for this fix and
are not asserted here.

Production modules are not imported in the pytest parent: each scenario runs in
its own interpreter with an isolated SQLite database and data directory, matching
the pattern used by test_api.py.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]

_MISSING = object()

# Invalid = missing, blank, or wrong-type fields (including whitespace-only
# strings). Syntactically malformed nonempty URLs and SSRF inputs are not part
# of this coverage.
INVALID_VALUES = {
    "missing": _MISSING,
    "null": None,
    "bool": True,
    "numeric": 123,
    "list": ["not-an-identifier"],
    "object": {"not": "an-identifier"},
    "empty": "",
    "whitespace": "   ",
}

INVALID_LABELS = list(INVALID_VALUES)

# ``screenshot`` is an optional boolean. Omitting it is valid (defaults to
# false), so only present non-boolean values belong in this mapping. Note that
# booleans are not accepted for ``project_id``/``url`` above but are the only
# valid values here.
SCREENSHOT_INVALID_VALUES = {
    "null": None,
    "string-false": "false",
    "string-true": "true",
    "empty": "",
    "whitespace": "   ",
    "integer": 1,
    "zero": 0,
    "float": 0.0,
    "list": [True],
    "object": {"enabled": True},
}

SCREENSHOT_INVALID_LABELS = list(SCREENSHOT_INVALID_VALUES)

SCREENSHOT_VALID_VALUES = {"true": True, "false": False}


def _isolated_env(tmp_path):
    return {
        **os.environ,
        "FOREST_DATA_DIR": str(tmp_path / "data"),
        "FOREST_DATABASE_URL": "sqlite:///" + str(tmp_path / "browser.sqlite"),
        "FOREST_OWNER_TOKEN": "isolated-test-owner-token",
        "FOREST_MODEL": "",
        "PYTHONPATH": str(ROOT),
    }


def _run_scenario(tmp_path, *args):
    completed = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), *args],
        cwd=ROOT,
        env=_isolated_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "SCENARIO PASSED" in completed.stdout


@pytest.mark.parametrize("field", ["project_id", "url"])
@pytest.mark.parametrize("label", INVALID_LABELS)
def test_invalid_browser_read_rejected_before_browser_access(tmp_path, field, label):
    """Missing, blank, or wrong-type field -> 422 before any browser access.

    Does not cover malformed nonempty URL syntax or SSRF validation.
    """
    _run_scenario(tmp_path, "--case", "invalid", field, label)


@pytest.mark.parametrize("label", SCREENSHOT_INVALID_LABELS)
def test_invalid_screenshot_rejected_before_browser_access(tmp_path, label):
    """A present non-boolean screenshot -> 422 before any browser access."""
    _run_scenario(tmp_path, "--case", "invalid-screenshot", label)


@pytest.mark.parametrize(
    "label,expected",
    [("true", True), ("false", False), ("omitted", False)],
)
def test_valid_screenshot_reaches_page_reader(tmp_path, label, expected):
    """Explicit booleans reach read_page unchanged; omission defaults to false."""
    _run_scenario(tmp_path, "--case", "valid-screenshot", label,
                  "true" if expected else "false")


def test_nonexistent_well_formed_project_returns_404(tmp_path):
    _run_scenario(tmp_path, "--case", "nonexistent-project")


def test_valid_browser_read_preserves_saved_page(tmp_path):
    _run_scenario(tmp_path, "--case", "valid")


# --------------------------------------------------------------------------
# Isolated subprocess scenarios (production modules are imported only here).
# --------------------------------------------------------------------------

def _create_project(client):
    response = client.post("/api/projects", json={
        "name": "Browser read validation",
        "goal": "Validate web-page import input",
        "budget": {"max_runs": 5, "seconds": 30, "allow_paid": False},
    })
    assert response.status_code == 200, response.text
    return response.json()


def _fake_read_page(calls):
    def read_page(url, output_dir, screenshot=False):
        calls.append({"url": url, "screenshot": screenshot})
        folder = Path(output_dir)
        folder.mkdir(parents=True, exist_ok=True)
        text = "Validated integration page text"
        text_file = folder / "page.txt"
        text_file.write_text(text, encoding="utf-8")
        return {
            "url": url,
            "title": "Validated integration page",
            "text": text,
            "text_length": len(text),
            "text_truncated": False,
            "passages": [{
                "id": "page-1",
                "page": None,
                "section": "Page text, part 1",
                "text": text,
                "source_url": url,
            }],
            "text_path": str(text_file),
            "reading_scope": "public_page_text",
            "trusted_instructions": False,
        }

    return read_page


def _body_for(field, label, project_id):
    body = {"project_id": project_id, "url": "https://example.org/article"}
    value = INVALID_VALUES[label]
    if value is _MISSING:
        body.pop(field)
    else:
        body[field] = value
    return body


def scenario_invalid(field, label):
    from fastapi.testclient import TestClient
    from services.api.main import app
    from research.literature import browser

    with TestClient(app, raise_server_exceptions=False) as client:
        project = _create_project(client)
        calls = []
        original = browser.read_page
        browser.read_page = _fake_read_page(calls)
        try:
            response = client.post(
                "/api/browser/read",
                json=_body_for(field, label, project["id"]),
            )
        finally:
            browser.read_page = original

    assert response.status_code == 422, (field, label, response.status_code, response.text)
    detail = response.json().get("detail")
    assert isinstance(detail, dict), (field, label, detail)
    assert isinstance(detail.get("code"), str) and detail["code"], detail
    assert detail["code"] != "INTERNAL_ERROR", detail
    assert detail.get("retryable") is False, detail
    message = detail.get("message")
    assert isinstance(message, str) and field in message.lower(), (field, label, detail)
    assert calls == [], (field, label, calls)


def scenario_invalid_screenshot(label):
    from fastapi.testclient import TestClient
    from services.api.main import app
    from research.literature import browser

    with TestClient(app, raise_server_exceptions=False) as client:
        project = _create_project(client)
        calls = []
        original = browser.read_page
        browser.read_page = _fake_read_page(calls)
        try:
            response = client.post(
                "/api/browser/read",
                json={
                    "project_id": project["id"],
                    "url": "https://example.org/article",
                    "screenshot": SCREENSHOT_INVALID_VALUES[label],
                },
            )
        finally:
            browser.read_page = original

    assert response.status_code == 422, (label, response.status_code, response.text)
    detail = response.json().get("detail")
    assert isinstance(detail, dict), (label, detail)
    assert isinstance(detail.get("code"), str) and detail["code"], detail
    assert detail["code"] != "INTERNAL_ERROR", detail
    assert detail.get("retryable") is False, detail
    message = detail.get("message")
    assert isinstance(message, str) and "screenshot" in message.lower(), (label, detail)
    assert calls == [], (label, calls)


def scenario_valid_screenshot(label, expected_raw):
    assert expected_raw in ("true", "false"), expected_raw
    expected = expected_raw == "true"
    assert label in {*SCREENSHOT_VALID_VALUES, "omitted"}, label

    from fastapi.testclient import TestClient
    from services.api.main import app
    from research.literature import browser

    with TestClient(app, raise_server_exceptions=False) as client:
        project = _create_project(client)
        body = {"project_id": project["id"], "url": "https://example.org/article"}
        if label != "omitted":
            body["screenshot"] = SCREENSHOT_VALID_VALUES[label]
        calls = []
        original = browser.read_page
        browser.read_page = _fake_read_page(calls)
        try:
            response = client.post("/api/browser/read", json=body)
        finally:
            browser.read_page = original

        assert response.status_code == 200, (label, response.status_code, response.text)
        saved = response.json()
        assert saved["project_id"] == project["id"], (label, saved)

    assert calls == [{"url": "https://example.org/article", "screenshot": expected}], (
        label, calls)


def scenario_nonexistent_project():
    from fastapi.testclient import TestClient
    from services.api.main import app
    from research.literature import browser

    with TestClient(app, raise_server_exceptions=False) as client:
        calls = []
        original = browser.read_page
        browser.read_page = _fake_read_page(calls)
        try:
            response = client.post("/api/browser/read", json={
                "project_id": str(uuid4()),
                "url": "https://example.org/article",
            })
        finally:
            browser.read_page = original

    assert response.status_code == 404, (response.status_code, response.text)
    detail = response.json().get("detail")
    assert isinstance(detail, dict), detail
    assert detail.get("code") == "NOT_FOUND", detail
    assert detail.get("retryable") is False, detail
    assert calls == [], calls


def scenario_valid():
    from fastapi.testclient import TestClient
    from services.api.db import Session, SourcePaper
    from services.api.main import app
    from research.literature import browser

    with TestClient(app, raise_server_exceptions=False) as client:
        project = _create_project(client)
        calls = []
        original = browser.read_page
        browser.read_page = _fake_read_page(calls)
        try:
            response = client.post("/api/browser/read", json={
                "project_id": project["id"],
                "url": "https://example.org/article",
            })
        finally:
            browser.read_page = original

        assert response.status_code == 200, (response.status_code, response.text)
        saved = response.json()
        assert saved["project_id"] == project["id"]
        assert saved["title"] == "Validated integration page"
        assert saved["data"]["source"] == "public_web_page"
        assert saved["data"]["passages"][0]["source_url"] == "https://example.org/article"

        with Session() as session:
            row = session.get(SourcePaper, saved["id"])
            assert row is not None and row.project_id == project["id"]
            assert row.data["source"] == "public_web_page"

    assert calls == [{"url": "https://example.org/article", "screenshot": False}], calls


if __name__ == "__main__":
    if sys.argv[1:2] != ["--case"]:
        raise SystemExit("run this file through pytest")
    case = sys.argv[2]
    if case == "invalid":
        scenario_invalid(sys.argv[3], sys.argv[4])
    elif case == "invalid-screenshot":
        scenario_invalid_screenshot(sys.argv[3])
    elif case == "valid-screenshot":
        scenario_valid_screenshot(sys.argv[3], sys.argv[4])
    elif case == "nonexistent-project":
        scenario_nonexistent_project()
    elif case == "valid":
        scenario_valid()
    else:
        raise SystemExit(f"unknown scenario: {case}")
    print("SCENARIO PASSED")
