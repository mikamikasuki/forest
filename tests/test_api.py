"""Real FastAPI/SQLAlchemy integration in isolated interpreter/database processes.

No production module is imported in the pytest parent: each scenario gets its
own temporary FOREST_DATA_DIR and database before Settings or SQLAlchemy load.
"""
from __future__ import annotations

import io
import json
import lzma
import os
import socket
import struct
import subprocess
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

import pytest

ROOT = Path(__file__).resolve().parents[1]


def pdf_bytes(text):
    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=200)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)}),
    })
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 12 Tf 20 100 Td ({text}) Tj ET".encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def ok(response, status=200):
    assert response.status_code == status, f"{response.status_code}: {response.text[:4000]}"
    return response.json()


def await_intervention(client, identifier):
    import time
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        receipt = ok(client.get('/api/interventions/' + identifier))
        if receipt['status'] == 'applied': return receipt
        time.sleep(.02)
    raise AssertionError(receipt)


def create(client):
    return ok(client.post("/api/projects", json={"name": "Integration research", "goal": "Compare measured results", "budget": {"max_runs": 50, "seconds": 300, "allow_paid": False}}))


def graph(client, project):
    return ok(client.get(f"/api/projects/{project['id']}/graph"))


def command(client, project, operation, targets=None, **params):
    g = graph(client, project)
    return client.post(f"/api/projects/{project['id']}/graph/commands", json={"request_id": str(uuid4()), "expected_revision": g["revision"], "operation": operation, "targets": targets or [], "params": params})


def add_node(client, project, **fields):
    result = ok(command(client, project, "add_node", title="Baseline", type="experiment", **fields))
    return result["graph"]["nodes"][-1]


def case_delete_reconnect_preserves_file_producer_in_run_to_here(client, app):
    project = create(client)
    config = {"kind": "command", "command": ["python", "-c", "print(1)"]}
    producer = add_node(client, project, config=config)
    middle = add_node(client, project, inputs=[{"node_id": producer["id"], "path": "sample.csv"}])
    final = add_node(client, project, config=config)
    ok(command(client, project, "add_dependency", source=middle["id"], target=final["id"]))

    ok(command(client, project, "delete_node", [middle["id"]], strategy="reconnect"))
    queued = ok(client.post(f"/api/nodes/{final['id']}/run",
                            json={"request_id": "run-after-delete", "scope": "to_here"}))
    runs = queued.get("runs", [queued])
    assert [run["node_id"] for run in runs] == [producer["id"], final["id"]]
    assert runs[1]["dependencies"] == [runs[0]["id"]]


def case_edit_node_rejects_nontext_fields(client, app):
    project = create(client)
    node = add_node(client, project, instructions="Retain this instruction")
    url = f"/api/nodes/{node['id']}"
    before = graph(client, project)
    for field in ("title", "instructions"):
        for value in (None, 5, True, [], {}):
            response = client.patch(url, json={
                "expected_revision": before["revision"], field: value,
            })
            assert response.status_code == 422, response.text[:2000]
            detail = response.json()["detail"]
            assert detail["code"] == "invalid_command"
            assert f"params.{field}" in detail["message"]
            assert detail["retryable"] is False
            assert graph(client, project) == before
    ok(client.patch(url, json={
        "expected_revision": before["revision"],
        "title": "Revised title", "instructions": "",
    }))
    edited = ok(client.get(url))
    assert edited["title"] == "Revised title"
    assert edited["instructions"] == ""


def case_bootstrap_and_persistence(client, app):
    health = ok(client.get("/api/health"))
    assert health["database"] == "sqlite"
    p = create(client)
    n = add_node(client, p, instructions="Reproduce the baseline")
    assert "forest_owner" in client.cookies
    renamed = ok(client.patch(f"/api/projects/{p['id']}", json={"name": "Revised title", "goal": "New controlled target", "expected_revision": 1}))
    assert renamed["revision"] == 2
    g = graph(client, p)
    assert g["goal"] == "New controlled target"
    assert g["nodes"][0]["instructions"] == "Reproduce the baseline"
    packet = ok(client.get(f"/api/nodes/{n['id']}/context"))
    assert packet["controls"]["goal"] == "New controlled target"
    from services.api.db import Session, Node, Project
    with Session() as session:
        assert session.get(Project, p["id"]).name == "Revised title"
        assert session.get(Node, n["id"]).instructions == "Reproduce the baseline"
    assert ok(client.patch(f"/api/projects/{p['id']}", json={"archived": True}))["archived"]
    assert ok(client.get("/api/projects", params={"archived": True}))[0]["id"] == p["id"]
    ok(client.delete(f"/api/projects/{p['id']}"))
    assert client.get(f"/api/projects/{p['id']}").status_code == 404


def case_project_request_id_replay_covers_non_configuration_edits(client, app):
    project = create(client)
    request_id = 'project-name-replay'
    first = ok(client.patch(f"/api/projects/{project['id']}", json={
        'name': 'First name', 'expected_revision': project['revision'], 'request_id': request_id,
    }))
    assert first['intervention']['kind'] == 'project_edit'
    assert first['intervention']['impact']['changed_fields'] == ['name']
    replay = ok(client.patch(f"/api/projects/{project['id']}", json={
        'name': 'First name', 'expected_revision': first['revision'], 'request_id': request_id,
    }))
    assert replay['name'] == 'First name'
    conflict = client.patch(f"/api/projects/{project['id']}", json={
        'name': 'Second name', 'expected_revision': first['revision'], 'request_id': request_id,
    })
    assert conflict.status_code == 409
    assert conflict.json()['detail']['code'] == 'REQUEST_ID_CONFLICT'
    assert ok(client.get(f"/api/projects/{project['id']}"))['name'] == 'First name'


def case_project_configuration_receipt_excludes_transition_provenance(client, app):
    project = create(client)
    response = ok(client.patch(f"/api/projects/{project['id']}", json={
        'goal': 'Estimate a revised target',
        'reason': 'New evidence motivates a narrower target',
        'evidence_run_ids': [],
        'affected_branch_ids': [],
        'request_id': 'goal-transition-metadata',
    }))
    assert response['intervention']['impact']['changed_fields'] == ['goal']
    history = ok(client.get(f"/api/projects/{project['id']}/goal-contract"))
    assert history['current']['reason'] == 'New evidence motivates a narrower target'
    assert history['current']['evidence_run_ids'] == []
    assert history['current']['affected_branch_ids'] == []


def case_project_request_id_does_not_replay_other_intervention_kinds(client, app):
    project = create(client)
    from services.api.db import Session
    from services.interventions.models import Intervention
    with Session.begin() as session:
        session.add(Intervention(project_id=project['id'], request_id='shared-request', actor='owner',
                                 kind='graph', observed_revision=0, applied_revision=0,
                                 intent={'name': 'First name'}, impact={}, accepted_at='test'))
    conflict = client.patch(f"/api/projects/{project['id']}", json={
        'name': 'First name', 'request_id': 'shared-request', 'expected_revision': project['revision'],
    })
    assert conflict.status_code == 409
    assert conflict.json()['detail']['code'] == 'REQUEST_ID_CONFLICT'


def case_goal_contract_json_flag_and_number_create_distinct_versions(client, app):
    project = create(client)
    endpoint = f"/api/projects/{project['id']}"
    history_endpoint = endpoint + "/goal-contract"
    versions_endpoint = history_endpoint + "/versions"
    initial = ok(client.get(history_endpoint))["current"]
    old_contract = {"selection": True, "nested": {"criteria": [False, "fixed"]}, "success_criteria": [False]}
    old = ok(client.post(versions_endpoint, json={
        "contract": old_contract,
        "reason": "Use a categorical selection mode",
        "expected_goal_revision": initial["revision"],
    }))["current"]
    assert old["revision"] == initial["revision"] + 1
    assert type(old["contract"]["selection"]) is bool
    assert type(old["contract"]["nested"]["criteria"][0]) is bool

    new_contract = {"selection": 1, "nested": {"criteria": [0, "fixed"]}, "success_criteria": [0]}
    new = ok(client.post(versions_endpoint, json={
        "contract": new_contract,
        "reason": "Use a numeric count",
        "expected_goal_revision": old["revision"],
    }))["current"]
    assert new["revision"] == old["revision"] + 1
    assert new["parent_version_id"] == old["id"]
    assert type(new["contract"]["selection"]) is int
    assert type(new["contract"]["nested"]["criteria"][0]) is int
    assert type(new["success_criteria"][0]) is int

    # Verify the project config was actually persisted, not just the returned
    # in-memory contract or the separately stored version.
    saved = ok(client.get(endpoint))["config"]["goal_contract"]
    assert type(saved["selection"]) is int
    assert type(saved["nested"]["criteria"][0]) is int

    # Repeating an equivalent edit must not create another scientific version.
    retry = ok(client.post(versions_endpoint, json={
        "contract": {"nested": {"criteria": [0.0, "fixed"]}, "selection": 1.0, "success_criteria": [0.0]},
        "reason": "Retry the same numeric condition",
        "expected_goal_revision": new["revision"],
    }))["current"]
    assert retry["id"] == new["id"]
    history = ok(client.get(history_endpoint))["versions"]
    assert len(history) == initial["revision"] + 2
    assert type(history[-2]["contract"]["selection"]) is bool
    assert type(history[-1]["contract"]["selection"]) is int

    node = add_node(client, project, config={"kind": "command", "command": ["python", "-c", "print(1)"]})
    launch = ok(client.post(f"/api/nodes/{node['id']}/run", json={"request_id": "int-contract-run"}))
    run = launch.get("runs", [launch])[0]
    assert run["config"]["goal_contract_version_id"] == new["id"]
    assert type(run["config"]["goal_contract"]["contract"]["selection"]) is int

    # Graph-command edits write to the same ledger. Reverse the JSON type
    # conversion without changing the objective, and check the saved graph.
    revised = ok(command(client, project, "revise_goal", contract=old_contract, reason="Use flags again"))
    assert type(revised["graph"]["goal_contract"]["selection"]) is bool
    assert type(graph(client, project)["goal_contract"]["selection"]) is bool
    restored = ok(client.get(history_endpoint))["current"]
    assert restored["revision"] == new["revision"] + 1
    assert type(restored["success_criteria"][0]) is bool
    assert type(restored["contract"]["selection"]) is bool

    prior_run = ok(client.get(f"/api/runs/{run['id']}"))
    assert prior_run["config"]["goal_contract_version_id"] == new["id"]
    assert type(prior_run["config"]["goal_contract"]["contract"]["selection"]) is int

    # The older project PATCH route shares the same transition logic.
    config = ok(client.get(endpoint))["config"]
    ok(client.patch(endpoint, json={"config": {**config, "goal_contract": new_contract}}))
    latest = ok(client.get(history_endpoint))["current"]
    assert latest["revision"] == restored["revision"] + 1
    assert type(latest["contract"]["selection"]) is int
    assert type(ok(client.get(endpoint))["config"]["goal_contract"]["selection"]) is int


def case_project_metadata_edit_without_request_id_has_no_receipt(client, app):
    project = create(client)
    updated = ok(client.patch(f"/api/projects/{project['id']}", json={'name': 'No receipt'}))
    assert 'intervention' not in updated
    assert ok(client.get(f"/api/projects/{project['id']}/interventions")) == []


def case_library_pdf_paths_follow_project_copies(client, app):
    from services.api.common import project_dir

    project_id = create(client)["id"]
    root = project_dir(project_id)
    pdf = root / "library" / "source.pdf"
    pdf.parent.mkdir(parents=True, exist_ok=True)
    pdf.write_bytes(pdf_bytes("Original evidence"))
    source = ok(client.post("/api/library/import", json={
        "project_id": project_id, "identifier": str(pdf),
    }))
    original = f"/api/library/{source['id']}"
    ok(client.post(original + "/reindex"))
    external = str(root.with_name(root.name + "-another") / "library" / "source.pdf")
    for title, data in [
        ("Fallback", {"fulltext_path": str(pdf), "notes": str(pdf)}),
        ("Relative", {"pdf_path": "library/source.pdf"}),
        ("External", {"pdf_path": external}),
    ]:
        ok(client.post("/api/library/import", json={
            "project_id": project_id, "paper": {"title": title, **data},
        }))

    duplicate = ok(client.post(f"/api/projects/{project_id}/duplicate"))
    archive = client.post(f"/api/projects/{project_id}/export", json={})
    assert archive.status_code == 200
    imported = ok(client.post("/api/projects/import", files={
        "file": ("project.zip", archive.content, "application/zip"),
    }))
    for copy in (duplicate, imported):
        rows = ok(client.get("/api/library", params={"project_id": copy["id"]}))
        papers = {row["title"]: row for row in rows}
        assert papers["External"]["data"]["pdf_path"] == external
        assert client.post(f"/api/library/{papers['External']['id']}/reindex").status_code == 403
        assert papers["Fallback"]["data"]["notes"] == str(pdf)
        assert papers["Relative"]["data"]["pdf_path"] == "library/source.pdf"
        for title in (source["title"], "Fallback"):
            endpoint = f"/api/library/{papers[title]['id']}"
            ok(client.post(endpoint + "/reindex"))
            assert ok(client.get(endpoint + "/passages"))[0]["data"]["text"] == "Original evidence"

        ok(client.post(f"/api/projects/{copy['id']}/upload", params={"directory": "library"},
                       files={"file": ("source.pdf", pdf_bytes("Updated evidence"))}))
        copied = f"/api/library/{papers[source['title']]['id']}"
        assert ok(client.get(copied + "/passages")) == []
        ok(client.post(copied + "/reindex"))
        assert ok(client.get(copied + "/passages"))[0]["data"]["text"] == "Updated evidence"
    assert ok(client.get(original + "/passages"))[0]["data"]["text"] == "Original evidence"
    assert ok(client.get(original))["data"]["pdf_path"] == str(pdf)


def case_library_reindex_replaces_passage_rows(client, app):
    from services.api.common import project_dir
    from services.api.db import Session, SourcePassage
    from sqlalchemy import select
    from research.literature import sources

    project = create(client)
    pdf_path = project_dir(project["id"]) / "library" / "source.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.write_bytes(b"test PDF placeholder")
    source = ok(client.post("/api/library/import", json={
        "project_id": project["id"],
        "paper": {"title": "Reindexed source", "pdf_path": str(pdf_path),
                  "passages": [{"text": "OLD ABSTRACT SENTINEL", "page": 0}]},
    }))
    endpoint = f"/api/library/{source['id']}"
    assert [row["data"]["text"] for row in ok(client.get(endpoint + "/passages"))] == ["OLD ABSTRACT SENTINEL"]

    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(sources, "extract_pdf", lambda _path: [
            {"text": "NEW FULLTEXT SENTINEL", "page": 1},
            {"text": "SECOND FULLTEXT SENTINEL", "page": 2},
        ])
        ok(client.post(endpoint + "/reindex"))
        passages = ok(client.get(endpoint + "/passages"))
        assert [row["data"]["text"] for row in passages] == [
            "NEW FULLTEXT SENTINEL", "SECOND FULLTEXT SENTINEL",
        ]
        with Session() as session:
            rows = list(session.scalars(select(SourcePassage).where(
                SourcePassage.project_id == project["id"])))
            assert [row.data["text"] for row in rows if row.data.get("paper_id") == source["id"]] == [
                "NEW FULLTEXT SENTINEL", "SECOND FULLTEXT SENTINEL",
            ]

        monkeypatch.setattr(sources, "extract_pdf", lambda _path: [])
        ok(client.post(endpoint + "/reindex"))
        assert ok(client.get(endpoint + "/passages")) == []
    finally:
        monkeypatch.undo()


def case_library_pdf_upload_invalidates_replaced_source(client, app):
    from services.api.common import project_dir
    from services.api.db import Session, SourcePaper, SourcePassage
    from sqlalchemy import select

    project = create(client)
    upload_endpoint = f"/api/projects/{project['id']}/upload"
    first_path = "library/source.pdf"
    other_path = "library/other.pdf"
    first_absolute_path = str(project_dir(project["id"]) / first_path)
    first_upload = client.post(
        upload_endpoint,
        params={"directory": "library"},
        files={"file": ("source.pdf", pdf_bytes("OLD PDF SENTINEL"))},
    )
    assert first_upload.status_code == 200, first_upload.text
    other_upload = client.post(
        upload_endpoint,
        params={"directory": "library"},
        files={"file": ("other.pdf", pdf_bytes("UNRELATED PDF SENTINEL"))},
    )
    assert other_upload.status_code == 200, other_upload.text

    other_absolute_path = str(project_dir(project["id"]) / other_path)
    source = ok(client.post("/api/library/import", json={
        "project_id": project["id"],
        "paper": {"title": "Replacement source", "pdf_path": first_absolute_path,
                  "fulltext_path": other_absolute_path},
    }))
    unrelated = ok(client.post("/api/library/import", json={
        "project_id": project["id"],
        "paper": {"title": "Replacement source", "doi": "10.1234/unrelated",
                  "fulltext_path": other_absolute_path},
    }))
    source_endpoint = f"/api/library/{source['id']}"
    unrelated_endpoint = f"/api/library/{unrelated['id']}"
    ok(client.post(source_endpoint + "/reindex"))
    ok(client.post(unrelated_endpoint + "/reindex"))
    assert [row["data"]["text"] for row in ok(client.get(source_endpoint + "/passages"))] == [
        "OLD PDF SENTINEL"
    ]
    assert [row["data"]["text"] for row in ok(client.get(unrelated_endpoint + "/passages"))] == [
        "UNRELATED PDF SENTINEL"
    ]

    other_project = create(client)
    other_upload_endpoint = f"/api/projects/{other_project['id']}/upload"
    other_project_upload = client.post(
        other_upload_endpoint,
        params={"directory": "library"},
        files={"file": ("source.pdf", pdf_bytes("OTHER PROJECT SENTINEL"))},
    )
    assert other_project_upload.status_code == 200, other_project_upload.text
    other_project_source = ok(client.post("/api/library/import", json={
        "project_id": other_project["id"],
        "paper": {"title": "Replacement source", "pdf_path": first_path},
    }))
    other_project_endpoint = f"/api/library/{other_project_source['id']}"
    ok(client.post(other_project_endpoint + "/reindex"))
    assert [row["data"]["text"] for row in ok(
        client.get(other_project_endpoint + "/passages"))] == ["OTHER PROJECT SENTINEL"]

    with Session() as session:
        before = session.get(SourcePaper, source["id"])
        unrelated_before = session.get(SourcePaper, unrelated["id"])
        other_project_before = session.get(SourcePaper, other_project_source["id"])
        source_revision = before.revision
        unrelated_revision = unrelated_before.revision
        other_project_revision = other_project_before.revision

    replaced_other_pdf = pdf_bytes("REPLACED OTHER PDF SENTINEL")
    other_replacement = client.post(
        upload_endpoint,
        params={"directory": "library"},
        files={"file": ("other.pdf", replaced_other_pdf)},
    )
    assert other_replacement.status_code == 200, other_replacement.text
    assert [row["data"]["text"] for row in ok(client.get(source_endpoint + "/passages"))] == [
        "OLD PDF SENTINEL"
    ]
    assert ok(client.get(unrelated_endpoint + "/passages")) == []
    assert [row["data"]["text"] for row in ok(
        client.get(other_project_endpoint + "/passages"))] == ["OTHER PROJECT SENTINEL"]
    with Session() as session:
        after_inactive = session.get(SourcePaper, source["id"])
        unrelated_after = session.get(SourcePaper, unrelated["id"])
        other_project_after = session.get(SourcePaper, other_project_source["id"])
        assert after_inactive.revision == source_revision
        assert unrelated_after.revision == unrelated_revision + 1
        assert other_project_after.revision == other_project_revision

    replacement_pdf = pdf_bytes("NEW PDF SENTINEL")
    replacement = client.post(
        upload_endpoint,
        params={"directory": "library"},
        files={"file": ("source.pdf", replacement_pdf)},
    )
    assert replacement.status_code == 200, replacement.text
    assert ok(client.get(source_endpoint + "/passages")) == []
    assert ok(client.get(unrelated_endpoint + "/passages")) == []
    with Session() as session:
        after = session.get(SourcePaper, source["id"])
        unrelated_after = session.get(SourcePaper, unrelated["id"])
        assert after.revision == source_revision + 1
        assert after.data["passages"] == []
        assert unrelated_after.revision == unrelated_revision + 1
        rows = list(session.scalars(select(SourcePassage).where(
            SourcePassage.project_id == project["id"]
        )))
        assert [row.data["text"] for row in rows if row.data.get("paper_id") == source["id"]] == []

    ok(client.post(source_endpoint + "/reindex"))
    assert [row["data"]["text"] for row in ok(client.get(source_endpoint + "/passages"))] == [
        "NEW PDF SENTINEL"
    ]
    with Session() as session:
        current_revision = session.get(SourcePaper, source["id"]).revision
        assert current_revision == source_revision + 2
    downloaded_before_rejected = client.get(
        f"/api/projects/{project['id']}/download", params={"path": first_path}
    )
    assert downloaded_before_rejected.status_code == 200
    assert downloaded_before_rejected.content == replacement_pdf

    rejected = client.post(
        upload_endpoint,
        params={"directory": "library", "overwrite": "false"},
        files={"file": ("source.pdf", pdf_bytes("REJECTED PDF SENTINEL"))},
    )
    assert rejected.status_code == 409
    downloaded_after_rejected = client.get(
        f"/api/projects/{project['id']}/download", params={"path": first_path}
    )
    assert downloaded_after_rejected.status_code == 200
    assert downloaded_after_rejected.content == replacement_pdf
    assert [row["data"]["text"] for row in ok(client.get(source_endpoint + "/passages"))] == [
        "NEW PDF SENTINEL"
    ]
    with Session() as session:
        assert session.get(SourcePaper, source["id"]).revision == current_revision


def case_library_compare_validates_source_ids(client, app):
    from services.api.db import Session, SourcePaper

    endpoint = "/api/library/compare"
    for body in ({}, {"ids": None}, {"ids": "source"}, {"ids": 5},
                 {"ids": True}, {"ids": [1]}, {"ids": ["source", None]}):
        detail = ok(client.post(endpoint, json=body), 422)["detail"]
        assert detail["code"] == "INVALID_SOURCE_IDS"
        assert detail["retryable"] is False

    project_id = create(client)["id"]
    other_project_id = create(client)["id"]
    with Session.begin() as session:
        papers = [
            SourcePaper(project_id=project_id, title="First"),
            SourcePaper(project_id=project_id, title="Second"),
            SourcePaper(project_id=other_project_id, title="Other"),
        ]
        session.add_all(papers)
        session.flush()
        first, second, other = [paper.id for paper in papers]

    assert ok(client.post(endpoint, json={"ids": []})) == {"papers": []}
    selected = ok(client.post(endpoint, json={"ids": [second, first]}))["papers"]
    assert [paper["id"] for paper in selected] == [second, first]
    assert [paper["title"] for paper in selected] == ["Second", "First"]
    assert ok(client.post(endpoint, json={"ids": ["missing"]}), 404)["detail"]["code"] == "NOT_FOUND"
    assert ok(client.post(endpoint, json={"ids": [first, other]}), 400)["detail"]["code"] == "CROSS_PROJECT"


def case_library_search_validates_parameters_before_provider_call(client, app):
    from unittest.mock import patch

    endpoint = "/api/library/search"
    with patch("research.literature.sources.search", return_value=[]) as search:
        for body, code in (
            ({}, "INVALID_SEARCH_QUERY"),
            ({"query": None}, "INVALID_SEARCH_QUERY"),
            ({"query": "   "}, "INVALID_SEARCH_QUERY"),
            ({"query": 123}, "INVALID_SEARCH_QUERY"),
            ({"query": "test", "source": []}, "INVALID_SEARCH_SOURCE"),
            ({"query": "test", "source": "unknown"}, "INVALID_SEARCH_SOURCE"),
            ({"query": "test", "limit": "8"}, "INVALID_SEARCH_LIMIT"),
            ({"query": "test", "limit": True}, "INVALID_SEARCH_LIMIT"),
        ):
            detail = ok(client.post(endpoint, json=body), 422)["detail"]
            assert detail["code"] == code
            assert detail["retryable"] is False
        search.assert_not_called()

        assert ok(client.post(endpoint, json={"query": "test"})) == {"results": []}
        search.assert_called_once_with("test", "crossref", 8)
        assert ok(client.post(endpoint, json={"query": "test", "source": "arxiv", "limit": 50})) == {"results": []}
        search.assert_called_with("test", "arxiv", 30)

        search.side_effect = RuntimeError("provider unavailable")
        detail = ok(client.post(endpoint, json={"query": "test"}), 502)["detail"]
        assert detail["code"] == "LITERATURE_SEARCH_FAILED"
        assert detail["retryable"] is True


def case_library_import_validates_project_id_before_side_effects(client, app):
    from unittest.mock import patch

    route = "/api/library/import"
    project_id = create(client)["id"]
    single = ok(client.post(route, json={"project_id": project_id, "paper": {"title": "Single paper"}}))
    batch = ok(client.post(route, json={"project_id": project_id, "paper": [
        {"title": "First batch paper"}, {"title": "Second batch paper"},
    ]}))["records"]
    saved = [single, *batch]
    assert [paper["title"] for paper in saved] == ["Single paper", "First batch paper", "Second batch paper"]
    assert all(paper["project_id"] == project_id for paper in saved)

    with (
        patch("services.api.resources.project_dir") as project_dir,
        patch("services.api.resources.Session") as session,
        patch("research.literature.sources.import_identifier") as import_identifier,
    ):
        cases = [{}]
        cases.extend({"project_id": value} for value in (None, "", " \t\n", 7, True, [], {}))
        for fields in cases:
            response = client.post(route, json={"paper": {"title": "Rejected paper"}, **fields})
            detail = ok(response, 422)["detail"]
            assert detail["code"] == "INVALID_PROJECT_ID"
            assert "project_id" in detail["message"]
            assert detail["retryable"] is False
        project_dir.assert_not_called()
        session.assert_not_called()
        import_identifier.assert_not_called()

    current = ok(client.get("/api/library", params={"project_id": project_id}))
    assert {paper["id"]: paper for paper in current} == {paper["id"]: paper for paper in saved}


def case_library_citation_keys_match_project_export(client, app):
    from unittest.mock import patch

    from pybtex.database import parse_string
    from services.api.common import project_dir
    from services.api.db import Session, SourcePaper

    def entry_keys(text):
        return list(parse_string(text, "bibtex").entries)

    project_id = create(client)["id"]
    pdf_path = project_dir(project_id) / "library" / "legacy.pdf"
    pdf_path.parent.mkdir(exist_ok=True)
    pdf_path.write_bytes(pdf_bytes("Legacy text"))
    with Session.begin() as session:
        legacy = SourcePaper(project_id=project_id, title="Legacy paper", status="available", data={
            "authors": ["Jane Smith"], "year": 2024, "doi": "10.9999/legacy",
            "bibtex": "@article{stale-key, title={Legacy paper}}",
            "pdf_path": "library/legacy.pdf",
        })
        session.add(legacy)
        session.flush()
        legacy_id = legacy.id
        remaining_legacy = SourcePaper(
            project_id=project_id, title="Another legacy paper", status="available",
            data={"authors": ["Jane Smith"], "year": 2024, "doi": "10.9999/another-legacy"},
        )
        session.add(remaining_legacy)
        session.flush()
        remaining_legacy_id = remaining_legacy.id

    items = [
        {"title": [title], "author": [{"given": "Jane", "family": "Smith"}],
         "published": {"date-parts": [[2024]]}, "DOI": doi}
        for title, doi in [("First paper", "10.9999/first"), ("Second paper", "10.9999/second")]
    ]
    with patch("research.literature.sources._get") as get:
        get.return_value.json.return_value = {"message": {"items": items}}
        results = ok(client.post("/api/library/search", json={"query": "paper"}))["results"]

    def save(paper):
        return ok(client.post("/api/library/import", json={"project_id": project_id, "paper": paper}))

    first, second = [save(result) for result in results]
    assert entry_keys(first["data"]["bibtex"]) != entry_keys(second["data"]["bibtex"])
    assert save(results[1])["data"]["bibtex"] == second["data"]["bibtex"]
    custom = save({"title": "Imported key", "citation_key": "custom"})
    collision = save({"title": "Another imported key", "citation_key": "CUSTOM"})
    assert entry_keys(custom["data"]["bibtex"]) == ["custom"]
    assert entry_keys(collision["data"]["bibtex"])[0].casefold() != "custom"
    exported = client.get("/api/library/export-bibtex", params={"project_id": project_id})
    assert exported.status_code == 200
    entries = parse_string(exported.text, "bibtex").entries
    assert len(entries) == 6
    listed = ok(client.get("/api/library", params={"project_id": project_id}))
    assert len(listed) == 6
    for record in listed:
        [key] = entry_keys(record["data"]["bibtex"])
        assert entries[key].fields["title"] == record["title"]
    [paged] = ok(client.get("/api/library", params={"project_id": project_id, "limit": 1, "offset": 2}))
    [paged_key] = entry_keys(paged["data"]["bibtex"])
    assert entries[paged_key].fields["title"] == paged["title"]
    assert entries["Smith20240"].fields["title"] == "Legacy paper"
    reindexed = ok(client.post(f"/api/library/{legacy_id}/reindex"))
    assert entry_keys(reindexed["data"]["bibtex"]) == ["Smith20240"]
    remaining_legacy_key = next(key for key, entry in entries.items()
                                if entry.fields["title"] == "Another legacy paper")

    ok(client.delete(f"/api/library/{legacy_id}"))
    current = ok(client.get(f"/api/library/{remaining_legacy_id}"))
    assert entry_keys(current["data"]["bibtex"]) == [remaining_legacy_key]

    with Session.begin() as session:
        duplicate_ids = []
        for title in ["Older explicit key", "Later explicit key"]:
            row = SourcePaper(project_id=project_id, title=title, status="available",
                              data={"citation_key": "duplicate"})
            session.add(row)
            session.flush()
            duplicate_ids.append(row.id)
    older_id, later_id = duplicate_ids
    current = ok(client.get(f"/api/library/{later_id}"))
    [duplicate_key] = entry_keys(current["data"]["bibtex"])
    assert duplicate_key == "duplicate-2"
    ok(client.patch(f"/api/library/{older_id}", json={"data": {"citation_key": "renamed"}}))
    exported = client.get("/api/library/export-bibtex", params={"project_id": project_id})
    assert parse_string(exported.text, "bibtex").entries[duplicate_key].fields["title"] == "Later explicit key"

    for record in [first, second, custom, collision]:
        current = ok(client.get(f"/api/library/{record['id']}"))
        assert entry_keys(current["data"]["bibtex"]) == entry_keys(record["data"]["bibtex"])


def case_library_stable_identifiers_preserve_distinct_sources(client, app):
    project = create(client)
    title = "Shared editorial title"

    doi_alpha = ok(client.post("/api/library/import", json={
        "project_id": project["id"],
        "paper": {"title": title, "doi": "10.9999/forest94-alpha",
                  "passages": [{"text": "ALPHA PASSAGE", "page": 1}]},
    }))
    doi_beta = ok(client.post("/api/library/import", json={
        "project_id": project["id"],
        "paper": {"title": title, "doi": "10.9999/forest94-beta",
                  "passages": [{"text": "BETA PASSAGE", "page": 2}]},
    }))
    assert doi_alpha["id"] != doi_beta["id"]
    assert [row["data"]["text"] for row in ok(
        client.get(f"/api/library/{doi_alpha['id']}/passages"))] == ["ALPHA PASSAGE"]
    assert [row["data"]["text"] for row in ok(
        client.get(f"/api/library/{doi_beta['id']}/passages"))] == ["BETA PASSAGE"]

    doi_repeat = ok(client.post("/api/library/import", json={
        "project_id": project["id"],
        "paper": {"title": "Updated alpha title", "doi": doi_alpha["data"]["doi"],
                  "passages": [{"text": "REPLACEMENT MUST NOT WIN", "page": 3}]},
    }))
    assert doi_repeat["id"] == doi_alpha["id"]

    arxiv_v1 = ok(client.post("/api/library/import", json={
        "project_id": project["id"],
        "paper": {"title": title, "arxiv_id": "2401.12345v1",
                  "passages": [{"text": "ARXIV V1 PASSAGE", "page": 4}]},
    }))
    arxiv_v2 = ok(client.post("/api/library/import", json={
        "project_id": project["id"],
        "paper": {"title": "Version two title", "arxiv_id": "2401.12345v2",
                  "passages": [{"text": "ARXIV V2 MUST NOT WIN", "page": 5}]},
    }))
    assert arxiv_v2["id"] == arxiv_v1["id"]
    arxiv_distinct = ok(client.post("/api/library/import", json={
        "project_id": project["id"],
        "paper": {"title": title, "arxiv_id": "2401.67890",
                  "passages": [{"text": "DISTINCT ARXIV PASSAGE", "page": 6}]},
    }))
    assert arxiv_distinct["id"] != arxiv_v1["id"]
    assert len(ok(client.get("/api/library", params={"project_id": project["id"]}))) == 4
    assert [row["data"]["text"] for row in ok(
        client.get(f"/api/library/{arxiv_v1['id']}/passages"))] == ["ARXIV V1 PASSAGE"]


def case_library_title_fallback_requires_unidentified_records(client, app):
    project = create(client)
    title = "Title fallback control"

    unidentified = ok(client.post("/api/library/import", json={
        "project_id": project["id"],
        "paper": {"title": title, "passages": [{"text": "TITLE ONLY", "page": 1}]},
    }))
    identified_doi = ok(client.post("/api/library/import", json={
        "project_id": project["id"],
        "paper": {"title": title, "doi": "10.9999/forest94-identified",
                  "passages": [{"text": "DOI SOURCE", "page": 2}]},
    }))
    identified_arxiv = ok(client.post("/api/library/import", json={
        "project_id": project["id"],
        "paper": {"title": title, "arxiv_id": "2401.54321",
                  "passages": [{"text": "ARXIV SOURCE", "page": 3}]},
    }))
    assert len({unidentified["id"], identified_doi["id"], identified_arxiv["id"]}) == 3

    unidentified_repeat = ok(client.post("/api/library/import", json={
        "project_id": project["id"],
        "paper": {"title": "  TITLE FALLBACK CONTROL  ",
                  "passages": [{"text": "REPLACEMENT MUST NOT WIN", "page": 4}]},
    }))
    assert unidentified_repeat["id"] == unidentified["id"]
    assert [row["data"]["text"] for row in ok(
        client.get(f"/api/library/{unidentified['id']}/passages"))] == ["TITLE ONLY"]

    other_project = create(client)
    isolated = ok(client.post("/api/library/import", json={
        "project_id": other_project["id"],
        "paper": {"title": title, "doi": identified_doi["data"]["doi"],
                  "passages": [{"text": "OTHER PROJECT", "page": 5}]},
    }))
    assert isolated["id"] != identified_doi["id"]
    isolated_unidentified = ok(client.post("/api/library/import", json={
        "project_id": other_project["id"],
        "paper": {"title": title, "passages": [{"text": "IDENTIFIED FIRST", "page": 6}]},
    }))
    assert isolated_unidentified["id"] != isolated["id"]
    assert len(ok(client.get("/api/library", params={"project_id": project["id"]}))) == 3
    assert len(ok(client.get("/api/library", params={"project_id": other_project["id"]}))) == 2


def case_agent_import_replay_after_update(client, app):
    from sqlalchemy import select
    from research.literature import agent_tools
    from services.api.common import project_dir
    from services.api.db import Event, Session

    pid = create(client)["id"]
    calls = []

    def fetch(identifier, folder):
        calls.append(identifier)
        return {"title": "Fixture", "doi": "10.9999/fixture",
                "passages": [{"id": identifier, "text": identifier}]}

    def deliver(action, version, project=pid):
        return agent_tools.import_source(project, project_dir(project), {"identifier": version}, action)

    def events():
        with Session() as session:
            return set(session.scalars(select(Event.id).where(
                Event.project_id == pid, Event.type == "artifact_available")))

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(agent_tools, "import_identifier", fetch)
        first = deliver("a", "one")["source"]
        second = deliver("b", "two")["source"]
        assert first["id"] == second["id"]
        url = "/api/library/" + first["id"]
        before = ok(client.get(url))
        passages = ok(client.get(url + "/passages"))
        emitted = events()
        assert len(emitted) == len(passages) == 2

        for action in ("a", "a", "b"):
            replay = deliver(action, "one" if action == "a" else "two")
            assert replay["replayed"] and replay["source"]["revision"] == second["revision"]
            assert replay["source"]["data"]["passages"][0]["text"] == "two"
        assert ok(client.get(url)) == before
        assert ok(client.get(url + "/passages")) == passages
        assert events() == emitted
        assert calls == ["one", "two"]
        assert deliver("a", "one", create(client)["id"])["source"]["id"] != first["id"]

        ok(client.delete(url))
        with pytest.raises(ValueError, match="no longer exists"):
            deliver("a", "one")
        for invalid in (None, "", " ", "bad/id", "x" * 161):
            with pytest.raises(ValueError, match="action ID"):
                deliver(invalid, "one")
        assert calls == ["one", "two", "one"]
        assert deliver("c", "three")["source"]["id"] != first["id"]


def case_agent_import_concurrent_retry(client, app):
    from threading import Barrier
    from sqlalchemy import select
    from research.literature import agent_tools
    from services.api.common import project_dir
    from services.api.db import Event, Session

    pid = create(client)["id"]
    barrier = Barrier(2)
    folders = []

    def fetch(identifier, folder):
        if identifier == "concurrent":
            folders.append(folder)
            barrier.wait(timeout=10)
        return {"title": "Fixture", "doi": "10.9999/fixture", "passages": [{"text": identifier}]}

    def deliver(identifier):
        return agent_tools.import_source(pid, project_dir(pid), {"identifier": identifier}, identifier)

    def abort(*args):
        raise RuntimeError("injected failure")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(agent_tools, "import_identifier", fetch)
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(deliver, ["concurrent"] * 2))
        assert len(set(folders)) == 2
        assert sum(bool(row.get("replayed")) for row in results) == 1
        assert results[0]["source"]["id"] == results[1]["source"]["id"]
        url = "/api/library/" + results[0]["source"]["id"]
        with patch.context() as fault:
            fault.setattr(agent_tools, "emit", abort)
            with pytest.raises(RuntimeError, match="injected failure"):
                deliver("retry")
        assert ok(client.get(url))["revision"] == 0
        assert len(ok(client.get(url + "/passages"))) == 1
        with Session() as session:
            assert len(list(session.scalars(select(Event.id).where(
                Event.project_id == pid, Event.type == "artifact_available")))) == 1
        assert deliver("retry")["source"]["revision"] == 1
        assert len(ok(client.get(url + "/passages"))) == 2


def case_agent_import_legacy_receipt(client, app):
    from research.literature import agent_tools
    from services.api.common import project_dir
    from services.api.db import LiteratureImportReceipt, Migration, Session, SourcePaper, migrate

    pid = create(client)["id"]
    with Session.begin() as session:
        session.delete(session.get(Migration, 7))
        paper = SourcePaper(project_id=pid, title="Legacy", data={
            "doi": "10.9999/fixture", "origin_action_id": "old"})
        session.add(paper)
    migrate()
    migrate()
    with Session() as session:
        assert session.get(LiteratureImportReceipt, (pid, "old")).source_id == paper.id
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(agent_tools, "import_identifier", lambda *args: {
            "title": "Legacy", "doi": "10.9999/fixture", "passages": [{"text": "updated"}]})
        args = {"identifier": "fixture"}
        updated = agent_tools.import_source(pid, project_dir(pid), args, "new")
        replay = agent_tools.import_source(pid, project_dir(pid), args, "old")
        assert replay["replayed"] and replay["source"]["id"] == paper.id
        assert replay["source"]["revision"] == updated["source"]["revision"] == 1


def case_agent_import_stable_identifiers_preserve_sources(client, app):
    from copy import deepcopy

    from research.literature import agent_tools
    from services.api.common import project_dir

    records = {
        "doi-alpha": {"title": "Shared agent title", "doi": "10.9999/forest435-alpha",
                      "arxiv_id": None, "passages": [{"text": "AGENT ALPHA", "page": 1}]},
        "doi-beta": {"title": "Shared agent title", "doi": "10.9999/forest435-beta",
                     "arxiv_id": None, "passages": [{"text": "AGENT BETA", "page": 2}]},
        "doi-alpha-update": {"title": "Updated agent title", "doi": "10.9999/forest435-alpha",
                              "arxiv_id": None, "passages": [{"text": "AGENT ALPHA UPDATE", "page": 3}]},
        "arxiv-v1": {"title": "Shared agent title", "doi": None, "arxiv_id": "2401.43500v1",
                     "passages": [{"text": "AGENT ARXIV V1", "page": 4}]},
        "arxiv-v2": {"title": "Version two agent title", "doi": None, "arxiv_id": "2401.43500v2",
                     "passages": [{"text": "AGENT ARXIV V2", "page": 5}]},
        "title-only": {"title": "Agent title fallback", "doi": None, "arxiv_id": None,
                       "passages": [{"text": "AGENT TITLE ONLY", "page": 6}]},
        "title-only-repeat": {"title": "  AGENT TITLE FALLBACK  ", "doi": None, "arxiv_id": None,
                              "passages": [{"text": "AGENT TITLE REPEAT", "page": 7}]},
    }

    def fake_import(identifier, output_dir):
        return deepcopy(records[identifier])

    project = create(client)
    other_project = create(client)
    patch = pytest.MonkeyPatch()
    try:
        patch.setattr(agent_tools, "import_identifier", fake_import)

        def import_agent(project_id, identifier, action_id):
            return agent_tools.import_source(
                project_id, project_dir(project_id), {"identifier": identifier}, action_id
            )

        alpha = import_agent(project["id"], "doi-alpha", "agent-alpha")
        replay = import_agent(project["id"], "doi-alpha", "agent-alpha")
        assert replay["replayed"] is True
        beta = import_agent(project["id"], "doi-beta", "agent-beta")
        assert alpha["source"]["id"] != beta["source"]["id"]
        assert [row["data"]["text"] for row in ok(
            client.get(f"/api/library/{alpha['source']['id']}/passages"))] == ["AGENT ALPHA"]
        assert [row["data"]["text"] for row in ok(
            client.get(f"/api/library/{beta['source']['id']}/passages"))] == ["AGENT BETA"]

        alpha_update = import_agent(project["id"], "doi-alpha-update", "agent-alpha-update")
        assert alpha_update["source"]["id"] == alpha["source"]["id"]
        alpha_passages = [row["data"]["text"] for row in ok(
            client.get(f"/api/library/{alpha['source']['id']}/passages"))]
        assert alpha_passages == ["AGENT ALPHA", "AGENT ALPHA UPDATE"]
        assert "AGENT BETA" not in alpha_passages

        arxiv_v1 = import_agent(project["id"], "arxiv-v1", "agent-arxiv-v1")
        arxiv_v2 = import_agent(project["id"], "arxiv-v2", "agent-arxiv-v2")
        assert arxiv_v2["source"]["id"] == arxiv_v1["source"]["id"]
        assert [row["data"]["text"] for row in ok(
            client.get(f"/api/library/{arxiv_v1['source']['id']}/passages"))] == [
                "AGENT ARXIV V1", "AGENT ARXIV V2"
            ]

        title_only = import_agent(project["id"], "title-only", "agent-title-only")
        title_repeat = import_agent(project["id"], "title-only-repeat", "agent-title-repeat")
        assert title_repeat["source"]["id"] == title_only["source"]["id"]
        doi_same_title = import_agent(project["id"], "doi-beta", "agent-doi-after-title")
        assert doi_same_title["source"]["id"] == beta["source"]["id"]
        assert doi_same_title["source"]["id"] != title_only["source"]["id"]

        isolated = import_agent(other_project["id"], "doi-alpha", "other-project-alpha")
        assert isolated["source"]["id"] not in {
            alpha["source"]["id"], beta["source"]["id"]
        }

        assert [row["data"]["text"] for row in ok(
            client.get(f"/api/library/{alpha['source']['id']}/passages"))] == alpha_passages
    finally:
        patch.undo()


def case_agent_local_pdf_does_not_inherit_unrelated_acceptance_title(client, app):
    from research.literature import agent_tools
    from services.api.common import project_dir

    project = create(client)
    workspace = project_dir(project["id"])
    workspace.mkdir(parents=True, exist_ok=True)
    pdf = workspace / "Unrelated-Local-Study.pdf"
    pdf.write_bytes(pdf_bytes("Unrelated Local Study"))
    acceptance_text = workspace / "acceptance.txt"
    acceptance_text.write_text("Attention is All you Need", encoding="utf-8")

    patch = pytest.MonkeyPatch()
    try:
        patch.setattr(agent_tools, "_official", lambda *_args: True)
        patch.setattr(agent_tools, "read_page", lambda *_args: {
            "url": "https://papers.nips.cc/paper/2017/hash/example-Abstract.html",
            "title": "Attention is All you Need",
            "text": "Attention is All you Need",
            "text_path": str(acceptance_text),
        })

        result = agent_tools.import_source(
            project["id"], workspace,
            {"identifier": pdf.name,
             "acceptance_url": "https://papers.nips.cc/paper/2017/hash/example-Abstract.html"},
            "agent-unrelated-local-pdf",
        )

        source = result["source"]["data"]
        assert result["source"]["title"] == "Unrelated-Local-Study"
        assert "acceptance_url" not in source
        assert "acceptance_kind" not in source
        assert "acceptance-record" not in {p["id"] for p in source["passages"]}

        matching_pdf = workspace / "Attention-is-All-you-Need.pdf"
        matching_pdf.write_bytes(pdf_bytes("Attention is All you Need"))
        matching = agent_tools.import_source(
            project["id"], workspace,
            {"identifier": matching_pdf.name,
             "acceptance_url": "https://papers.nips.cc/paper/2017/hash/example-Abstract.html"},
            "agent-matching-local-pdf",
        )["source"]["data"]
        assert matching["title"] == "Attention is All you Need"
        assert matching["acceptance_url"].endswith("example-Abstract.html")
        assert matching["acceptance_title_match"] is True
        assert "acceptance-record" in {p["id"] for p in matching["passages"]}
    finally:
        patch.undo()


def case_graph_receipts_cycles_and_schema(client, app):
    p = create(client)
    path = f"/api/projects/{p['id']}/graph/commands"
    body = {"request_id": "one-logical-add", "expected_revision": 0, "operation": "add_node", "params": {"title": "A", "type": "experiment"}, "run": False}
    first = ok(client.post(path, json=body))
    assert ok(client.post(path, json=body)) == first
    assert len(graph(client, p)["nodes"]) == 1
    bad = {**body, "request_id": "new-stale-request"}
    conflict = client.post(path, json=bad)
    assert conflict.status_code == 409 and conflict.json()["detail"]["code"] == "REVISION_CONFLICT"
    n1 = first["graph"]["nodes"][0]
    n2 = add_node(client, p)
    ok(command(client, p, "add_dependency", source=n1["id"], target=n2["id"]))
    cycle = command(client, p, "add_dependency", source=n2["id"], target=n1["id"])
    assert cycle.status_code == 422 and cycle.json()["detail"]["code"] == "dependency_cycle"
    assert len(graph(client, p)["edges"]) == 1
    assert client.post(path, json={"request_id": "no-revision", "operation": "add_node"}).status_code == 422
    assert client.post(path, json={**body, "unknown": "field"}).status_code == 422
    assert client.post(path, json={**body, "project_id": str(uuid4())}).status_code == 422
    preview = ok(client.post(path.replace("commands", "preview"), json={**body, "request_id": "preview", "expected_revision": graph(client, p)["revision"]}))
    assert preview["changed_nodes"]
    assert len(graph(client, p)["nodes"]) == 2


def case_concurrent_edit_collision(client, app):
    p = create(client)
    n = add_node(client, p)
    def edit(index):
        return client.post(f"/api/projects/{p['id']}/graph/commands", json={"request_id": f"window-{index}", "expected_revision": 1,
                           "operation": "edit_node", "targets": [n["id"]], "params": {"instructions": f"change-{index}"}})
    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(pool.map(edit, range(6)))
    assert sorted(r.status_code for r in responses) == [200, 409, 409, 409, 409, 409], [(r.status_code, r.text) for r in responses]
    winner = next(i for i, r in enumerate(responses) if r.status_code == 200)
    assert graph(client, p)["nodes"][0]["instructions"] == f"change-{winner}"
    assert graph(client, p)["revision"] == 2


def case_fork_merge_undo_and_files(client, app):
    p = create(client)
    n = add_node(client, p)
    main = graph(client, p)["branches"][0]
    path = main["workspace"] + "/model.py"
    ok(client.put(f"/api/projects/{p['id']}/file", json={"path": path, "content": "base\n", "expected_revision": 0}))
    fork_result = ok(command(client, p, "fork_branch", [n["id"]], name="Candidate"))
    await_intervention(client, fork_result['intervention']['id'])
    fork = fork_result["graph"]["branches"][-1]
    fork_path = fork["workspace"] + "/model.py"
    assert ok(client.get(f"/api/projects/{p['id']}/file", params={"path": fork_path}))["content"] == "base\n"
    ok(client.put(f"/api/projects/{p['id']}/file", json={"path": path, "content": "left\n", "expected_revision": 1}))
    ok(client.put(f"/api/projects/{p['id']}/file", json={"path": fork_path, "content": "right\n", "expected_revision": 0}))
    comparison = ok(client.get("/api/branches/compare", params={"left": main["id"], "right": fork["id"]}))
    assert comparison["mode"] == "three_way"
    assert comparison["files"][0]["status"] == "conflict"
    collision = command(client, p, "merge_branches", left=main["id"], right=fork["id"])
    assert collision.status_code == 409
    result = ok(command(client, p, "merge_branches", left=main["id"], right=fork["id"], resolution={"files": {"model.py": {"content": "combined\n"}}}))
    await_intervention(client, result['intervention']['id'])
    merged = result["graph"]["branches"][-1]
    assert ok(client.get(f"/api/projects/{p['id']}/file", params={"path": merged["workspace"] + "/model.py"}))["content"] == "combined\n"
    undone = ok(command(client, p, "undo"))
    assert len(undone["graph"]["branches"]) == 2
    assert "_history" not in undone["graph"]
    redone = ok(command(client, p, "redo"))
    assert len(redone["graph"]["branches"]) == 3
    assert redone["graph"]["branches"][-1]["requires_revalidation"]


def case_file_revision_and_escape(client, app):
    p = create(client)
    endpoint = f"/api/projects/{p['id']}/file"
    assert ok(client.put(endpoint, json={"path": "code/train.py", "content": "print(1)", "expected_revision": 0}))["revision"] == 1
    assert client.put(endpoint, json={"path": "code/train.py", "content": "lost", "expected_revision": 0}).status_code == 409
    assert ok(client.get(endpoint, params={"path": "code/train.py"}))["content"] == "print(1)"
    assert client.put(endpoint, json={"path": "../outside", "content": "escape"}).status_code == 403
    root = Path(os.environ["FOREST_DATA_DIR"]) / "projects" / p["id"]
    secret = root.parent / "outside.txt"
    secret.write_text("do not read")
    (root / "symlink.txt").symlink_to(secret)
    assert client.get(endpoint, params={"path": "symlink.txt"}).status_code == 403
    assert client.get(endpoint, params={"path": str(secret)}).status_code == 403
    ok(client.delete(endpoint, params={"path": "code/train.py"}))
    assert client.get(endpoint, params={"path": "code/train.py"}).status_code == 404


def case_delete_recreate_invalidates_stale_file_revisions(client, app):
    project = create(client)
    endpoint = f"/api/projects/{project['id']}/file"

    path = "notes/revision-aba.txt"
    original = ok(client.put(endpoint, json={
        "path": path, "content": "original bytes\n", "expected_revision": 0,
    }))
    assert original["revision"] == 1
    ok(client.delete(endpoint, params={"path": path}))
    stale_after_delete = client.put(endpoint, json={
        "path": path, "content": "stale editor\n",
        "expected_revision": original["revision"],
    })
    assert stale_after_delete.status_code == 409
    assert client.get(endpoint, params={"path": path}).status_code == 404
    workspace = Path(os.environ["FOREST_DATA_DIR"]) / "projects" / project["id"]
    (workspace / path).write_text("executor regenerated bytes\n")
    regenerated = ok(client.get(endpoint, params={"path": path}))
    assert regenerated == {
        "path": path,
        "content": "executor regenerated bytes\n",
        "revision": 2,
        "origin": "executor_or_import",
    }
    ok(client.delete(endpoint, params={"path": path}))
    recreated = ok(client.put(endpoint, json={
        "path": path, "content": "new bytes\n",
    }))
    assert recreated["revision"] == 4
    stale = client.put(endpoint, json={
        "path": path, "content": "stale editor\n", "expected_revision": original["revision"],
    })
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "REVISION_CONFLICT"
    assert ok(client.get(endpoint, params={"path": path})) == {
        "path": path, "content": "new bytes\n", "revision": 4, "origin": "user_edited",
    }

    directory = "results"
    tracked_path = f"{directory}/tracked.txt"
    tracked = ok(client.put(endpoint, json={
        "path": tracked_path, "content": "tracked original\n", "expected_revision": 0,
    }))
    untracked_path = f"{directory}/executor-output.txt"
    workspace = Path(os.environ["FOREST_DATA_DIR"]) / "projects" / project["id"]
    (workspace / directory / "executor-output.txt").write_text("executor original\n")
    untracked = ok(client.get(endpoint, params={"path": untracked_path}))
    assert untracked["revision"] == 0
    assert untracked["origin"] == "executor_or_import"

    ok(client.delete(endpoint, params={"path": directory}))
    stale_untracked_after_delete = client.put(endpoint, json={
        "path": untracked_path,
        "content": "stale executor editor\n",
        "expected_revision": untracked["revision"],
    })
    assert stale_untracked_after_delete.status_code == 409
    assert client.get(endpoint, params={"path": untracked_path}).status_code == 404
    tracked_new = ok(client.put(endpoint, json={
        "path": tracked_path, "content": "tracked replacement\n",
    }))
    untracked_new = ok(client.put(endpoint, json={
        "path": untracked_path, "content": "executor replacement\n",
    }))
    assert tracked_new["revision"] == 3
    assert untracked_new["revision"] == 2

    stale_tracked = client.put(endpoint, json={
        "path": tracked_path, "content": "stale tracked editor\n",
        "expected_revision": tracked["revision"],
    })
    stale_untracked = client.put(endpoint, json={
        "path": untracked_path, "content": "stale executor editor\n",
        "expected_revision": untracked["revision"],
    })
    assert stale_tracked.status_code == stale_untracked.status_code == 409
    assert ok(client.get(endpoint, params={"path": tracked_path}))["content"] == "tracked replacement\n"
    assert ok(client.get(endpoint, params={"path": untracked_path}))["content"] == "executor replacement\n"


def case_rename_invalidates_stale_untracked_file_path(client, app):
    project = create(client)
    endpoint = f"/api/projects/{project['id']}/file"
    old_path = "outputs/untracked-result.txt"
    new_path = "outputs/renamed-result.txt"
    project_root = Path(os.environ["FOREST_DATA_DIR"]) / "projects" / project["id"]
    source = project_root / old_path
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("executor result\n")

    opened = ok(client.get(endpoint, params={"path": old_path}))
    assert opened == {
        "path": old_path,
        "content": "executor result\n",
        "revision": 0,
        "origin": "executor_or_import",
    }
    ok(client.post(
        f"/api/projects/{project['id']}/file/rename",
        json={"path": old_path, "new_path": new_path},
    ))

    stale_save = client.put(endpoint, json={
        "path": old_path,
        "content": "stale editor write\n",
        "expected_revision": opened["revision"],
    })
    assert stale_save.status_code == 409
    assert stale_save.json()["detail"]["code"] == "REVISION_CONFLICT"
    assert client.get(endpoint, params={"path": old_path}).status_code == 404
    assert ok(client.get(endpoint, params={"path": new_path})) == {
        "path": new_path,
        "content": "executor result\n",
        "revision": 0,
        "origin": "executor_or_import",
    }

    source_directory = "sources"
    destination_directory = "archive"
    tracked_source = f"{source_directory}/tracked.txt"
    untracked_source = f"{source_directory}/untracked.txt"
    tracked_destination = f"{destination_directory}/tracked.txt"
    previous_destination = ok(client.put(endpoint, json={
        "path": tracked_destination,
        "content": "old destination bytes\n",
        "expected_revision": 0,
    }))
    ok(client.delete(endpoint, params={"path": tracked_destination}))
    (project_root / destination_directory).rmdir()
    tracked = ok(client.put(endpoint, json={
        "path": tracked_source,
        "content": "source tracked bytes\n",
        "expected_revision": 0,
    }))
    untracked_file = project_root / untracked_source
    untracked_file.parent.mkdir(parents=True, exist_ok=True)
    untracked_file.write_text("source executor bytes\n")
    untracked = ok(client.get(endpoint, params={"path": untracked_source}))
    assert untracked["revision"] == 0

    ok(client.post(
        f"/api/projects/{project['id']}/file/rename",
        json={"path": source_directory, "new_path": destination_directory},
    ))
    assert client.put(endpoint, json={
        "path": tracked_source,
        "content": "stale tracked bytes\n",
        "expected_revision": tracked["revision"],
    }).status_code == 409
    assert client.put(endpoint, json={
        "path": untracked_source,
        "content": "stale executor bytes\n",
        "expected_revision": untracked["revision"],
    }).status_code == 409
    assert client.put(endpoint, json={
        "path": tracked_destination,
        "content": "stale destination bytes\n",
        "expected_revision": previous_destination["revision"],
    }).status_code == 409
    assert client.get(endpoint, params={"path": tracked_source}).status_code == 404
    assert client.get(endpoint, params={"path": untracked_source}).status_code == 404
    assert ok(client.get(endpoint, params={"path": tracked_destination})) == {
        "path": tracked_destination,
        "content": "source tracked bytes\n",
        "revision": 3,
        "origin": "user_edited",
    }
    assert ok(client.get(endpoint, params={"path": f"{destination_directory}/untracked.txt"})) == {
        "path": f"{destination_directory}/untracked.txt",
        "content": "source executor bytes\n",
        "revision": 0,
        "origin": "executor_or_import",
    }


def case_posix_backslash_file_revision_keys(client, app):
    assert os.name == "posix"
    project = create(client)
    endpoint = f"/api/projects/{project['id']}/file"
    project_root = Path(os.environ["FOREST_DATA_DIR"]) / "projects" / project["id"]

    # On POSIX this is one filename containing a backslash, distinct from the
    # nested path with the same spelling after an incorrect backslash rewrite.
    backslash_path = r"records\entry.txt"
    slash_path = "records/entry.txt"
    untracked = project_root / backslash_path
    untracked.parent.mkdir(parents=True, exist_ok=True)
    untracked.write_text("original backslash-name bytes\n")
    opened = ok(client.get(endpoint, params={"path": backslash_path}))
    assert opened["revision"] == 0

    ok(client.delete(endpoint, params={"path": backslash_path}))
    nested_create = ok(client.put(endpoint, json={
        "path": slash_path,
        "content": "independent nested file\n",
        "expected_revision": 0,
    }))
    assert nested_create["revision"] == 1

    stale = client.put(endpoint, json={
        "path": backslash_path,
        "content": "stale backslash editor\n",
        "expected_revision": opened["revision"],
    })
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "REVISION_CONFLICT"
    assert client.get(endpoint, params={"path": backslash_path}).status_code == 404
    assert ok(client.get(endpoint, params={"path": slash_path}))["content"] == "independent nested file\n"

    rename_source = r"rename\untracked.txt"
    rename_target = r"renamed\untracked.txt"
    source = project_root / rename_source
    source.write_text("rename source bytes\n")
    rename_opened = ok(client.get(endpoint, params={"path": rename_source}))
    assert rename_opened["revision"] == 0
    ok(client.post(
        f"/api/projects/{project['id']}/file/rename",
        json={"path": rename_source, "new_path": rename_target},
    ))
    stale_rename = client.put(endpoint, json={
        "path": rename_source,
        "content": "stale renamed editor\n",
        "expected_revision": rename_opened["revision"],
    })
    assert stale_rename.status_code == 409
    assert stale_rename.json()["detail"]["code"] == "REVISION_CONFLICT"
    assert client.get(endpoint, params={"path": rename_source}).status_code == 404
    assert ok(client.get(endpoint, params={"path": rename_target}))["content"] == "rename source bytes\n"


def case_full_export_preserves_branch_merge_base(client, app):
    project = create(client)
    node = add_node(client, project)
    root = f"/api/projects/{project['id']}"
    main = graph(client, project)["branches"][0]
    ok(client.put(root + "/file", json={"path": main["workspace"] + "/model.py", "content": "value = 1\n", "expected_revision": 0}))
    result = ok(command(client, project, "fork_branch", [node["id"]], name="Candidate"))
    await_intervention(client, result["intervention"]["id"])
    fork = graph(client, project)["branches"][-1]
    ok(client.put(root + "/file", json={"path": fork["workspace"] + "/model.py", "content": "value = 2\n", "expected_revision": 0}))

    def compare(left, right):
        result = ok(client.get("/api/branches/compare", params={"left": left["id"], "right": right["id"]}))
        return result["mode"], {item["path"]: item["status"] for item in result["files"]}

    assert compare(main, fork) == ("three_way", {"model.py": "right_changed"})
    archive = client.post(root + "/export", json={})
    assert archive.status_code == 200
    restored = ok(client.post("/api/projects/import", files={"file": ("project.zip", archive.content, "application/zip")}))
    branches = graph(client, restored)["branches"]
    right = next(b for b in branches if b["name"] == "Candidate")
    left = next(b for b in branches if b["id"] == right["parent_branch_id"])
    assert right["id"] != fork["id"]
    assert compare(left, right) == ("three_way", {"model.py": "right_changed"})
    merged = ok(command(client, restored, "merge_branches", left=left["id"], right=right["id"]))
    await_intervention(client, merged["intervention"]["id"])
    path = merged["graph"]["branches"][-1]["workspace"] + "/model.py"
    assert ok(client.get(f"/api/projects/{restored['id']}/file", params={"path": path}))["content"] == "value = 2\n"

    partial = client.post(root + "/export", json={"paths": [main["workspace"] + "/model.py"]})
    assert partial.status_code == 200
    with zipfile.ZipFile(io.BytesIO(partial.content)) as zipped:
        assert not any(path.startswith("files/.forest-bases/") for path in zipped.namelist())


def case_full_export_preserves_empty_branch_merge_base(client, app):
    project = create(client)
    node = add_node(client, project)
    root = f"/api/projects/{project['id']}"
    result = ok(command(client, project, "fork_branch", [node["id"]], name="Candidate"))
    await_intervention(client, result["intervention"]["id"])
    main, fork = graph(client, project)["branches"]
    ok(client.put(root + "/file", json={"path": fork["workspace"] + "/model.py", "content": "value = 2\n", "expected_revision": 0}))
    archive = client.post(root + "/export", json={})
    assert archive.status_code == 200
    restored = ok(client.post("/api/projects/import", files={"file": ("project.zip", archive.content, "application/zip")}))
    left, right = graph(client, restored)["branches"]
    comparison = ok(client.get("/api/branches/compare", params={"left": left["id"], "right": right["id"]}))
    assert comparison["mode"] == "three_way"
    assert {row["path"]: row["status"] for row in comparison["files"]} == {"model.py": "right_changed"}


def case_export_import_reference_roundtrip(client, app):
    p = create(client)
    n = add_node(client, p, config={"kind": "command", "command": ["python", "-c", "print(1)"]})
    run = ok(client.post(f"/api/nodes/{n['id']}/run", json={"request_id": "original-run"}))
    source_times = {
        "created_at": "2024-05-30T09:00:00+00:00",
        "started_at": "2024-05-30T09:01:12.125000+00:00",
        "finished_at": "2024-05-30T09:01:17.750000+00:00",
    }
    from services.api.db import Session, TaskRun
    with Session.begin() as session:
        row = session.get(TaskRun, run["id"])
        row.created_at = source_times["created_at"]
        row.started_at = source_times["started_at"]
        row.finished_at = source_times["finished_at"]
    # An imported queued run must be visibly interrupted, never silently restarted.
    fig = ok(client.post("/api/figures", json={"project_id": p["id"], "title": "Metrics", "data": {"run_ids": [run["id"]], "metric": "accuracy"}}))
    paper = ok(client.get(f"/api/papers/{p['id']}"))
    ok(client.patch(f"/api/papers/{p['id']}", json={"expected_revision": paper["revision"], "data": {"source": paper["data"]["source"], "bindings": [{"figure_id": fig["id"], "run_id": run["id"]}]}}))
    ok(client.put(f"/api/projects/{p['id']}/file", json={"path": run["output_path"] + "/stdout.txt", "content": "actual saved output\n"}))
    archive = client.post(f"/api/projects/{p['id']}/export", json={})
    assert archive.status_code == 200
    with zipfile.ZipFile(io.BytesIO(archive.content)) as zipped:
        archive_files = {item.filename: zipped.read(item.filename) for item in zipped.infolist()}
    manifest = json.loads(archive_files["forest-project.json"])
    manifest["runs"][0]["started_at"] = "not-an-ISO-timestamp"
    archive_files["forest-project.json"] = json.dumps(manifest).encode()
    invalid_archive = io.BytesIO()
    with zipfile.ZipFile(invalid_archive, "w", zipfile.ZIP_DEFLATED) as zipped:
        for name, content in archive_files.items():
            zipped.writestr(name, content)
    invalid = client.post("/api/projects/import", files={"file": ("invalid-time.zip", invalid_archive.getvalue(), "application/zip")})
    assert invalid.status_code == 400
    assert invalid.json()["detail"]["code"] == "INVALID_ARCHIVE"
    assert len(ok(client.get("/api/projects"))) == 1
    restored = ok(client.post("/api/projects/import", files={"file": ("project.zip", archive.content, "application/zip")}))
    new_graph = graph(client, restored)
    assert restored["id"] != p["id"] and new_graph["nodes"][0]["id"] != n["id"]
    new_runs = ok(client.get(f"/api/projects/{restored['id']}/runs"))
    assert new_runs[0]["status"] == "interrupted"
    assert {key: new_runs[0][key] for key in source_times} == source_times
    assert new_graph["nodes"][0]["execution_status"] == "interrupted"
    new_fig = ok(client.get("/api/figures", params={"project_id": restored["id"]}))[0]
    assert new_fig["data"]["run_ids"] == [new_runs[0]["id"]]
    new_paper = ok(client.get(f"/api/papers/{restored['id']}"))
    assert new_paper["data"]["bindings"] == [{"figure_id": new_fig["id"], "run_id": new_runs[0]["id"]}]
    assert ok(client.get(f"/api/runs/{new_runs[0]['id']}/output"))["text"] == "actual saved output\n"


def case_project_copy_preserves_tool_receipts(client, app):
    from research.planning.workspace_analysis import build_analysis_context
    from services.api.db import Project, Session, TaskRun, ToolExecution, uid
    from services.interventions.models import ActionDecision

    project, other = create(client), create(client)
    with Session.begin() as session:
        for owner in (project, other):
            run = TaskRun(project_id=owner["id"], request_id=uid(), kind="agent",
                          status="completed", output_path="runs/fixture")
            session.add(run)
            session.flush()
            action = uid()
            session.add(ToolExecution(id=action, run_id=run.id, tool="read_file", status="completed", elapsed=0.25,
                                      arguments={"path": "receipt-only-notes.txt"}, result={"content": run.id}))
            if owner == project:
                original_id = run.id
                session.add(ActionDecision(project_id=project["id"], run_id=run.id, action_id=action,
                                           observed_revision=0, proposed={"id": action, "tool": "read_file"},
                                           status="accepted"))
                session.add(ToolExecution(run_id=run.id, tool="python", status="failed",
                                          arguments={"code": "receipt-only-code"}, result={"error": "receipt-only-error"}))

    url = f"/api/projects/{project['id']}"
    original = ok(client.get(f"/api/runs/{original_id}"))["tools"]
    copied = ok(client.post(url + "/duplicate"))
    archive = client.post(url + "/export", json={})
    assert archive.status_code == 200
    with zipfile.ZipFile(io.BytesIO(archive.content)) as zipped:
        raw = zipped.read("forest-project.json")
        assert b"receipt-only-" not in raw
    restored = ok(client.post("/api/projects/import", files={
        "file": ("project.zip", archive.content, "application/zip"),
    }))
    seen = {row["id"] for row in original}
    for target in (copied, restored):
        with Session() as session:
            context = build_analysis_context(session, session.get(Project, target["id"]))
        [run] = context["runs"]
        assert run["id"] != original_id
        tools = ok(client.get(f"/api/runs/{run['id']}"))["tools"]
        assert len(tools) == len(context["tool_executions"]) == 2
        assert set(context["coverage"]["tool_execution_ids"]) == {row["id"] for row in tools}
        [decision] = context["resources"]["action_decisions"]
        assert decision["status"] == "stale"
        assert decision["run_id"] == run["id"]
        assert decision["action_id"] == next(row["id"] for row in tools if row["tool"] == "read_file")
        for receipt in tools:
            assert receipt["id"] not in seen and receipt["run_id"] == run["id"]
            seen.add(receipt["id"])
            source = next(row for row in original if row["tool"] == receipt["tool"])
            for key in ("status", "elapsed", "created_at", "updated_at"):
                assert receipt[key] == source[key]
            if target == copied:
                assert receipt["arguments"] == source["arguments"]
                assert receipt["result"] == source["result"]
            else:
                assert receipt["arguments"] == {}
                assert receipt["result"] == {"payload_omitted": True}
    assert ok(client.get(f"/api/runs/{original_id}"))["tools"] == original


def case_import_validates_tool_receipts(client, app):
    from services.api.db import TaskRun, Session, ToolExecution, uid

    project = create(client)
    with Session.begin() as session:
        run = TaskRun(project_id=project["id"], request_id=uid(), kind="agent", status="running")
        session.add(run)
        session.flush()
        session.add(ToolExecution(run_id=run.id, tool="read_file", status="running"))
    archive = client.post(f"/api/projects/{project['id']}/export", json={})
    assert archive.status_code == 200
    with zipfile.ZipFile(io.BytesIO(archive.content)) as zipped:
        manifest = json.loads(zipped.read("forest-project.json"))

    def restore():
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as zipped:
            zipped.writestr("forest-project.json", json.dumps(manifest))
        return client.post("/api/projects/import", files={"file": ("test.zip", output.getvalue(), "application/zip")})

    [receipt] = manifest["tool_executions"]
    for bad in ([dict(receipt, run_id=uid())], [receipt, receipt], [dict(receipt, result={"ok": True})], None):
        manifest["tool_executions"] = bad
        response = restore()
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "INVALID_ARCHIVE"
    assert len(ok(client.get("/api/projects"))) == 1
    manifest["tool_executions"] = [receipt]
    imported = ok(restore())
    [saved] = ok(client.get(f"/api/projects/{imported['id']}/runs"))
    [tool] = ok(client.get(f"/api/runs/{saved['id']}"))["tools"]
    assert tool["status"] == "interrupted"
    del manifest["tool_executions"]
    legacy = ok(restore())
    [saved] = ok(client.get(f"/api/projects/{legacy['id']}/runs"))
    assert ok(client.get(f"/api/runs/{saved['id']}"))["tools"] == []


def case_export_omits_task_environments(client, app):
    secret = "EXPORT_SECRET_SENTINEL"
    p = create(client)
    config = {
        "kind": "command", "command": ["python", "-c", "print(1)"], "seed": 7,
        "env": {"PROBE_TOKEN": secret},
        "remote": {"host": "worker.example", "env": {"REMOTE_TOKEN": secret}},
        "experiment_config": {"env": {"name": "CartPole-v1"}},
    }
    n = add_node(client, p, config=config)
    run = ok(client.post(f"/api/nodes/{n['id']}/run", json={"request_id": "environment-run"}))
    from services.api.common import project_dir
    from services.api.db import Session, TaskRun
    from services.interventions.models import ActionDecision
    arguments = {"command": ["python", "train.py"], "cwd": ".", "env": {"AGENT_TOKEN": secret}, "timeout": None}
    with Session.begin() as session:
        stored = session.get(TaskRun, run["id"])
        # A run keeps its environment here so that the worker can start the task.
        assert stored.config["env"] == {"PROBE_TOKEN": secret}
        session.add(ActionDecision(
            project_id=p["id"], run_id=run["id"], action_id="start", observed_revision=1,
            proposed={"type": "start_process", "args": arguments},
        ))
        output = project_dir(p["id"]) / stored.output_path
        output.mkdir(parents=True, exist_ok=True)
        (output / "task_config.json").write_text(json.dumps(stored.config))
        (output / "agent_job_bindings.json").write_text(json.dumps({"start": {
            "job_id": "job-1", "configuration": arguments, "command": arguments["command"],
            "launch_arguments": {key: arguments[key] for key in ("cwd", "env", "timeout")},
        }}))
    ok(client.put(f"/api/projects/{p['id']}/file", json={
        "path": "inputs/task_config.json", "content": '{"env": {"name": "MountainCar-v0"}}'}))

    exported = client.post(f"/api/projects/{p['id']}/export", json={})
    assert exported.status_code == 200, exported.text
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        members = {name: archive.read(name).decode() for name in archive.namelist()}
    assert [name for name, content in members.items() if secret in content] == []

    manifest = json.loads(members["forest-project.json"])
    record = json.loads(members[f"files/{run['output_path']}/task_config.json"])
    node = next(item for item in manifest["graph"]["nodes"] if item["id"] == n["id"])
    for saved in (manifest["runs"][0]["config"], node["config"], record):
        # Everything that is not a task environment stays portable.
        assert "env" not in saved
        assert saved["remote"] == {"host": "worker.example"}
        assert saved["experiment_config"] == {"env": {"name": "CartPole-v1"}}
        assert saved["seed"] == 7 and saved["command"] == config["command"]
    assert manifest["action_decisions"][0]["proposed"]["args"]["command"] == ["python", "train.py"]
    # An owner's own file that shares the name is not a worker record.
    assert json.loads(members["files/inputs/task_config.json"]) == {"env": {"name": "MountainCar-v0"}}
    ok(client.post("/api/projects/import", files={"file": ("project.zip", exported.content, "application/zip")}))


def case_export_keeps_inputs_during_concurrent_rename(client, app):
    import threading
    from concurrent.futures import wait
    from unittest.mock import patch

    from services.api import files

    project = create(client)
    endpoint = f"/api/projects/{project['id']}"
    inputs = {"a.csv", "b.csv"}
    for name in inputs:
        ok(client.put(f"{endpoint}/file", json={"path": name, "content": name}))
    add_node(client, project, inputs=[{"path": name} for name in sorted(inputs)])

    # Freeze the ZIP after its first input. Rename whichever file the filesystem
    # enumerated second, while the manifest still references both original paths.
    first_written = threading.Event()
    resume_export = threading.Event()
    rename_waiting = threading.Event()
    write = zipfile.ZipFile.write
    guard = files.file_publication_lock
    remaining = inputs.copy()

    def pause_zip(archive, path, *args, **kwargs):
        write(archive, path, *args, **kwargs)
        if Path(path).name in inputs and not first_written.is_set():
            remaining.remove(Path(path).name)
            first_written.set()
            assert resume_export.wait(10)

    def observe_guard(ident, relative):
        if relative in remaining:
            rename_waiting.set()
        return guard(ident, relative)

    with patch.object(zipfile.ZipFile, "write", pause_zip), patch.object(
        files, "file_publication_lock", observe_guard
    ), ThreadPoolExecutor(max_workers=2) as pool:
        export = pool.submit(client.post, f"{endpoint}/export", json={})
        try:
            assert first_written.wait(5)
            source, = remaining
            rename = pool.submit(client.post, f"{endpoint}/file/rename",
                                 json={"path": source, "new_path": "moved.csv"})
            assert rename_waiting.wait(5)
            # Let an unguarded rename finish before the archive walk resumes.
            wait([rename], timeout=0.5)
        finally:
            resume_export.set()
        response = export.result(timeout=10)
        ok(rename.result(timeout=10))

    assert response.status_code == 200, response.text
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        manifest = json.loads(archive.read("forest-project.json"))
        assert {ref["path"] for ref in manifest["graph"]["nodes"][0]["inputs"]} == inputs
        for name in inputs:
            assert archive.read(f"files/{name}") == name.encode()
        assert "files/moved.csv" not in archive.namelist()

    restored = ok(client.post("/api/projects/import", files={
        "file": ("snapshot.zip", response.content, "application/zip"),
    }))
    for name in inputs:
        assert ok(client.get(f"/api/projects/{restored['id']}/file", params={"path": name}))["content"] == name


def case_project_export_validates_path_prefixes(client, app):
    project = create(client)
    endpoint = f"/api/projects/{project['id']}"
    for name in ("keep.txt", "other.txt"):
        ok(client.put(f"{endpoint}/file", json={"path": name, "content": name}))

    for paths in (None, "keep.txt", {}, 1, [1], ["keep.txt", None]):
        detail = ok(client.post(f"{endpoint}/export", json={"paths": paths}), 422)["detail"]
        assert detail["code"] == "INVALID_EXPORT_PATHS"
        assert detail["retryable"] is False

    for body, included in (
        ({}, {"files/keep.txt", "files/other.txt"}),
        ({"paths": []}, {"files/keep.txt", "files/other.txt"}),
        ({"paths": ["keep"]}, {"files/keep.txt"}),
    ):
        response = client.post(f"{endpoint}/export", json=body)
        assert response.status_code == 200, response.text
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            assert set(archive.namelist()) & {"files/keep.txt", "files/other.txt"} == included
            manifest = json.loads(archive.read("forest-project.json"))
            assert manifest["project"]["id"] == project["id"]


def case_export_rejects_oversized_files_and_keeps_boundary_roundtrip(client, app):
    p = create(client)
    root = Path(os.environ["FOREST_DATA_DIR"]) / "projects" / p["id"]
    (root / "keep.txt").write_text("retained export file\n")

    oversized = root / "research" / "oversized-artifact.bin"
    oversized.parent.mkdir(parents=True)
    with oversized.open("wb") as stream:
        stream.truncate(100 * 1024 * 1024 + 1)

    rejected = client.post(f"/api/projects/{p['id']}/export", json={})
    assert rejected.status_code == 413
    detail = rejected.json()["detail"]
    assert detail["code"] == "EXPORT_FILE_TOO_LARGE"
    assert "research/oversized-artifact.bin" in detail["message"]
    assert "100 MiB" in detail["message"]

    selected = client.post(f"/api/projects/{p['id']}/export", json={"paths": ["keep.txt"]})
    assert selected.status_code == 200, selected.text
    with zipfile.ZipFile(io.BytesIO(selected.content)) as archive:
        assert archive.read("files/keep.txt") == b"retained export file\n"
        assert "files/research/oversized-artifact.bin" not in archive.namelist()

    oversized.unlink()
    boundary = root / "boundary-artifact.bin"
    with boundary.open("wb") as stream:
        stream.truncate(100 * 1024 * 1024)
        stream.seek(0)
        stream.write(b"boundary-start")
        stream.seek(-len(b"boundary-end"), os.SEEK_END)
        stream.write(b"boundary-end")
    exported = client.post(f"/api/projects/{p['id']}/export", json={})
    assert exported.status_code == 200, exported.text
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        assert archive.getinfo("files/boundary-artifact.bin").file_size == 100 * 1024 * 1024
        boundary_member = archive.open("files/boundary-artifact.bin")
        assert boundary_member.read(len(b"boundary-start")) == b"boundary-start"
        boundary_member.seek(-len(b"boundary-end"), os.SEEK_END)
        assert boundary_member.read() == b"boundary-end"
        assert archive.testzip() is None
    restored = client.post("/api/projects/import", files={
        "file": ("boundary-project.zip", exported.content, "application/zip"),
    })
    assert restored.status_code == 200, restored.text
    restored_root = Path(os.environ["FOREST_DATA_DIR"]) / "projects" / restored.json()["id"]
    assert (restored_root / "boundary-artifact.bin").stat().st_size == 100 * 1024 * 1024
    with (restored_root / "boundary-artifact.bin").open("rb") as restored_boundary:
        assert restored_boundary.read(len(b"boundary-start")) == b"boundary-start"
        restored_boundary.seek(-len(b"boundary-end"), os.SEEK_END)
        assert restored_boundary.read() == b"boundary-end"
    assert (restored_root / "keep.txt").read_text() == "retained export file\n"


def case_provider_retirement_advances_project_revision_and_rejects_stale_restore(client, app):
    provider = ok(client.post('/api/providers', json={
        'name': 'Retired provider', 'kind': 'openai',
        'base_url': 'http://127.0.0.1:1/v1', 'model': 'test-model',
    }))
    project = ok(client.post('/api/projects', json={
        'name': 'Provider-bound project', 'config': {'provider_id': provider['id']},
    }))
    node = add_node(client, project, config={'provider_id': provider['id']})
    before = ok(client.get(f"/api/projects/{project['id']}"))
    ok(client.post(f"/api/providers/{provider['id']}/retire", json={}))
    after = ok(client.get(f"/api/projects/{project['id']}"))
    assert 'provider_id' not in after['config']
    assert after['revision'] > before['revision']
    refreshed = next(item for item in graph(client, project)['nodes'] if item['id'] == node['id'])
    assert 'provider_id' not in refreshed['config']
    assert refreshed['revision'] > node['revision']
    stale = client.patch(f"/api/projects/{project['id']}", json={
        'expected_revision': before['revision'], 'config': {'provider_id': provider['id']}})
    assert stale.status_code == 409
    assert 'provider_id' not in ok(client.get(f"/api/projects/{project['id']}"))['config']


def case_project_provider_roundtrip_requires_explicit_resolution_when_missing(client, app):
    provider = ok(client.post('/api/providers', json={
        'name': 'Project archive provider', 'kind': 'openai',
        'base_url': 'http://127.0.0.1:1/v1', 'model': 'test-model',
    }))
    source = ok(client.post('/api/projects', json={
        'name': 'Provider-bound project', 'config': {'provider_id': provider['id']},
    }))
    exported = client.post(f"/api/projects/{source['id']}/export", json={})
    assert exported.status_code == 200
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        entries = {item.filename: archive.read(item.filename) for item in archive.infolist()}
    manifest = json.loads(entries['forest-project.json'])
    assert manifest['project']['config']['provider_id'] == provider['id']
    restored = ok(client.post('/api/projects/import', files={
        'file': ('provider-bound.zip', exported.content, 'application/zip'),
    }))
    assert restored['config']['provider_id'] == provider['id']

    manifest['project']['config']['provider_id'] = 'unavailable-provider-id'
    entries['forest-project.json'] = json.dumps(manifest).encode()
    unavailable_archive = io.BytesIO()
    with zipfile.ZipFile(unavailable_archive, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, contents in entries.items():
            archive.writestr(name, contents)
    ok(client.patch('/api/settings', json={'default_provider_id': provider['id']}))
    unresolved = ok(client.post('/api/projects/import', files={
        'file': ('unavailable-provider.zip', unavailable_archive.getvalue(), 'application/zip'),
    }))
    assert unresolved['config'].get('provider_id') is None
    assert unresolved['config']['provider_selection_required'] is True
    node = ok(command(client, unresolved, 'add_node', title='Research agent', type='agent'))['graph']['nodes'][-1]
    response = client.post(f"/api/nodes/{node['id']}/run", json={'request_id': str(uuid4())})
    assert response.status_code == 422
    assert response.json()['detail']['code'] == 'PROVIDER_SELECTION_REQUIRED'

    local_node = ok(command(
        client, unresolved, 'add_node', title='Local experiment', type='experiment',
        config={'command': ['true']},
    ))['graph']['nodes'][-1]
    local_run = client.post(f"/api/nodes/{local_node['id']}/run", json={'request_id': str(uuid4())})
    assert local_run.status_code == 200, local_run.text

    duplicate = ok(client.post(f"/api/projects/{unresolved['id']}/duplicate"))
    assert duplicate['config'].get('provider_id') is None
    assert duplicate['config']['provider_selection_required'] is True
    duplicate_agent = next(
        item for item in graph(client, duplicate)['nodes']
        if item['title'] == 'Research agent'
    )
    duplicate_run = client.post(f"/api/nodes/{duplicate_agent['id']}/run", json={'request_id': str(uuid4())})
    assert duplicate_run.status_code == 422
    assert duplicate_run.json()['detail']['code'] == 'PROVIDER_SELECTION_REQUIRED'

    resolved = ok(client.patch(f"/api/projects/{unresolved['id']}", json={
        'config': {**unresolved['config'], 'provider_id': provider['id']},
    }))
    assert resolved['config']['provider_id'] == provider['id']
    assert 'provider_selection_required' not in resolved['config']


def case_import_running_controller_requires_explicit_start(client, app, mode="assisted"):
    p = create(client)
    ok(client.patch(f"/api/projects/{p['id']}", json={"mode": mode}))
    source_branch_id = graph(client, p)["branches"][0]["id"]
    started = ok(client.post(f"/api/projects/{p['id']}/research/start", json={"autonomous": True, "branch_id": source_branch_id}))
    assert started["status"] == "running" and started["autonomous"] is True
    from services.worker.controller import advance_projects
    advance_projects()
    source_state = ok(client.get(f"/api/projects/{p['id']}/research"))
    assert source_state["controller"]["status"] == "running"
    assert source_state["controller"]["last_run"]
    assert source_state["active_runs"][0]["kind"] == "research_plan"

    archive = client.post(f"/api/projects/{p['id']}/export", json={})
    assert archive.status_code == 200
    imported = ok(client.post("/api/projects/import", files={"file": ("running-project.zip", archive.content, "application/zip")}))
    assert imported["mode"] == mode
    imported_id = imported["id"]
    imported_graph = graph(client, imported)
    imported_branch_id = imported_graph["branches"][0]["id"]
    before_tick = ok(client.get(f"/api/projects/{imported_id}/research"))
    imported_runs = ok(client.get(f"/api/projects/{imported_id}/runs"))
    assert before_tick["controller"]["status"] == "paused"
    assert before_tick["controller"]["autonomous"] is True
    assert imported_branch_id != source_branch_id
    assert before_tick["controller"]["branch_id"] == imported_branch_id
    assert "last_run" not in before_tick["controller"]
    assert before_tick["active_runs"] == []
    assert len(imported_runs) == 1 and imported_runs[0]["status"] == "interrupted"

    advance_projects()

    after_tick = ok(client.get(f"/api/projects/{imported_id}/research"))
    assert after_tick["controller"]["status"] == "paused"
    assert after_tick["active_runs"] == []
    assert ok(client.get(f"/api/projects/{imported_id}/runs")) == imported_runs
    source_after_tick = ok(client.get(f"/api/projects/{p['id']}/research"))
    assert source_after_tick["controller"]["status"] == "running"
    assert source_after_tick["active_runs"] == source_state["active_runs"]


def case_import_auto_mode_preserves_controller_pause_and_cleanup(client, app):
    case_import_running_controller_requires_explicit_start(client, app, mode="auto")


def case_cleanup_global_history_preserves_scoped_run_deletion(client, app):
    import datetime as dt
    from copy import deepcopy
    from services.api.common import project_dir
    from services.api.db import Project, Session, TaskRun

    projects=[create(client),create(client)]
    before={}
    run_ids={}
    outputs={}
    for project in projects:
        add_node(client,project)
        with Session.begin() as session:
            saved=session.get(Project,project['id'])
            saved.graph_meta={**saved.graph_meta,'cleanup_marker':project['id']}
            assert saved.graph_meta['_history']['undo']
            before[project['id']]=deepcopy(saved.graph_meta)
            run=TaskRun(project_id=project['id'],request_id='cleanup-fixture',kind='command',
                        status='completed',finished_at=(dt.datetime.now(dt.timezone.utc)-dt.timedelta(days=90)).isoformat())
            session.add(run); session.flush()
            run.output_path=f'runs/{run.id}'
            run_ids[project['id']]=run.id
            output=project_dir(project['id'])/run.output_path
            output.mkdir(parents=True)
            (output/'retained.txt').write_text('Synthetic cleanup fixture')
            outputs[project['id']]=output

    selected,other=projects
    assert ok(client.post('/api/settings/cleanup',json={
        'days':30,'project_id':selected['id'],'clear_edit_history':False}))=={'deleted_runs':1}
    with Session() as session:
        assert session.get(TaskRun,run_ids[selected['id']]) is None
        assert session.get(TaskRun,run_ids[other['id']]) is not None
        for project in projects:
            assert session.get(Project,project['id']).graph_meta==before[project['id']]
    assert not outputs[selected['id']].exists() and outputs[other['id']].is_dir()

    with Session.begin() as session:
        run=TaskRun(project_id=selected['id'],request_id='cleanup-second-fixture',kind='command',
                    status='completed',finished_at=(dt.datetime.now(dt.timezone.utc)-dt.timedelta(days=90)).isoformat())
        session.add(run); session.flush()
        run.output_path=f'runs/{run.id}'
        selected_output=project_dir(selected['id'])/run.output_path
        selected_output.mkdir(parents=True)
        (selected_output/'remove.txt').write_text('Synthetic cleanup fixture')
    assert ok(client.post('/api/settings/cleanup',json={
        'days':30,'project_id':selected['id'],'clear_edit_history':True}))=={'deleted_runs':1}
    with Session() as session:
        assert session.get(TaskRun,run_ids[other['id']]) is not None
        for project in projects:
            assert session.get(Project,project['id']).graph_meta=={
                key:value for key,value in before[project['id']].items() if key!='_history'}
    assert not selected_output.exists()
    assert (outputs[other['id']]/'retained.txt').read_text()=='Synthetic cleanup fixture'
    for project in projects:
        rejected=command(client,project,'undo')
        assert rejected.status_code==422,rejected.text
        assert rejected.json()['detail']['code']=='history_empty'
        assert len(graph(client,project)['nodes'])==1
    assert ok(client.post('/api/settings/cleanup',json={'days':30}))=={'deleted_runs':1}
    assert not outputs[other['id']].exists()


def case_export_does_not_follow_config_symlink(client, app):
    p = create(client)
    root = Path(os.environ["FOREST_DATA_DIR"]) / "projects" / p["id"]
    private = root.parent / "private.json"
    private.write_text(json.dumps({"private_marker": "OUTSIDE_PROJECT_SECRET"}))
    (root / "config.json").symlink_to(private)
    response = client.post(f"/api/projects/{p['id']}/export", json={})
    assert response.status_code == 200
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    assert not any(b"OUTSIDE_PROJECT_SECRET" in archive.read(name) for name in archive.namelist())


def case_export_keeps_config_json_that_is_not_an_object(client, app):
    p = create(client)
    root = Path(os.environ["FOREST_DATA_DIR"]) / "projects" / p["id"]
    values = {"sweep": [{"lr": 0.1}, {"lr": 0.01}], "label": "baseline", "single": {"lr": 0.1}}
    for name, value in values.items():
        (root / name).mkdir()
        (root / name / "config.json").write_text(json.dumps(value))
    (root / "single" / "config.json").write_text(json.dumps(
        {**values["single"], "provider_snapshot": {"id": "p"}, "credential_ref": "c"}))
    response = client.post(f"/api/projects/{p['id']}/export", json={})
    assert response.status_code == 200, response.text
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    assert {name: json.loads(archive.read(f"files/{name}/config.json")) for name in values} == values
    imported = ok(client.post("/api/projects/import", files={"file": ("project.zip", response.content)}))
    copy = root.parent / imported["id"]
    assert {name: json.loads((copy / name / "config.json").read_text()) for name in values} == values


def case_export_rejects_unreadable_config_json(client, app):
    p = create(client)
    endpoint = f"/api/projects/{p['id']}"
    root = Path(os.environ["FOREST_DATA_DIR"]) / "projects" / p["id"]
    controls = {
        "sweep": [{"lr": 0.1}, {"lr": 0.01}],
        "single": {"lr": 0.1},
    }
    ok(client.put(f"{endpoint}/file", json={
        "path": "sweep/config.json",
        "content": json.dumps(controls["sweep"]),
    }))
    ok(client.put(f"{endpoint}/file", json={
        "path": "single/config.json",
        "content": json.dumps({
            **controls["single"],
            "provider_snapshot": {"id": "p"},
            "credential_ref": "c",
        }),
    }))
    ok(client.put(f"{endpoint}/file", json={
        "path": "project/config.json",
        "content": '{"seed": 42, "credential_ref": "UNSANITIZED_CONFIG_SECRET"',
    }))

    rejected = client.post(f"{endpoint}/export", json={})
    assert rejected.status_code == 422, rejected.text
    detail = rejected.json()["detail"]
    assert detail["code"] == "EXPORT_INVALID_CONFIG_JSON"
    assert detail["retryable"] is False
    assert "project/config.json" in detail["message"]
    assert "UNSANITIZED_CONFIG_SECRET" not in rejected.text

    selected = client.post(f"{endpoint}/export", json={"paths": ["single", "sweep"]})
    assert selected.status_code == 200, selected.text
    with zipfile.ZipFile(io.BytesIO(selected.content)) as archive:
        assert "files/project/config.json" not in archive.namelist()
        assert {name: json.loads(archive.read(f"files/{name}/config.json")) for name in controls} == controls
    imported_selected = ok(client.post("/api/projects/import", files={"file": ("selected.zip", selected.content)}))
    selected_copy = root.parent / imported_selected["id"]
    assert not (selected_copy / "project" / "config.json").exists()
    assert {name: json.loads((selected_copy / name / "config.json").read_text()) for name in controls} == controls

    (root / "project" / "config.json").write_bytes(b'\xff\xfe{"credential_ref": "NON_UTF8_SECRET"}')
    rejected_bytes = client.post(f"{endpoint}/export", json={})
    assert rejected_bytes.status_code == 422, rejected_bytes.text
    bytes_detail = rejected_bytes.json()["detail"]
    assert bytes_detail["code"] == "EXPORT_INVALID_CONFIG_JSON"
    assert "project/config.json" in bytes_detail["message"]
    assert "NON_UTF8_SECRET" not in rejected_bytes.text

    ok(client.put(f"{endpoint}/file", json={
        "path": "project/config.json",
        "content": json.dumps({"seed": 42}),
    }))
    exported = client.post(f"{endpoint}/export", json={})
    assert exported.status_code == 200, exported.text
    imported = ok(client.post("/api/projects/import", files={"file": ("project.zip", exported.content)}))
    copy = root.parent / imported["id"]
    assert json.loads((copy / "project" / "config.json").read_text()) == {"seed": 42}
    assert {name: json.loads((copy / name / "config.json").read_text()) for name in controls} == controls


def case_unsafe_and_invalid_archive_rejected(client, app):
    p = create(client)
    content = client.post(f"/api/projects/{p['id']}/export", json={}).content
    source = zipfile.ZipFile(io.BytesIO(content))
    manifest = json.loads(source.read("forest-project.json"))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("forest-project.json", json.dumps(manifest))
        archive.writestr("files/../../outside", "escape")
    assert client.post("/api/projects/import", files={"file": ("unsafe.zip", out.getvalue())}).status_code == 400
    manifest["graph"]["edges"] = [{"id": str(uuid4()), "source": "deleted", "target": "also-deleted", "relation": "depends_on"}]
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("forest-project.json", json.dumps(manifest))
    assert client.post("/api/projects/import", files={"file": ("invalid.zip", out.getvalue())}).status_code == 422
    assert len(ok(client.get("/api/projects"))) == 1


def case_case_colliding_archive_paths_rejected(client, app):
    p = create(client)
    content = client.post(f"/api/projects/{p['id']}/export", json={}).content
    source = zipfile.ZipFile(io.BytesIO(content))
    manifest = json.loads(source.read("forest-project.json"))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("forest-project.json", json.dumps(manifest))
        archive.writestr("files/Readme.md", "UPPERCASE_NAME_CONTENT")
        archive.writestr("files/README.md", "LOWERCASE_NAME_CONTENT")
    rejected = client.post("/api/projects/import", files={"file": ("case.zip", out.getvalue(), "application/zip")})
    assert rejected.status_code == 400, rejected.text
    assert rejected.json()["detail"]["code"] == "INVALID_ARCHIVE"
    assert len(ok(client.get("/api/projects"))) == 1


def case_late_corrupt_archive_returns_invalid_archive_without_orphan_workspace(client, app):
    source = create(client)
    contents = {
        "code/00-before-corruption.bin": "valid member written before failure",
        "code/zz-corrupt.bin": "late CRC member " + ("0123456789abcdef" * 16),
    }
    for path, value in contents.items():
        response = client.put(
            f"/api/projects/{source['id']}/file",
            json={"path": path, "content": value, "expected_revision": 0},
        )
        assert response.status_code == 200, response.text

    exported = client.post(f"/api/projects/{source['id']}/export", json={})
    assert exported.status_code == 200
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        entries = [(item.filename, archive.read(item.filename)) for item in archive.infolist()]
    corrupt_name = "files/code/zz-corrupt.bin"
    ordered_entries = [(name, value) for name, value in entries if name != corrupt_name]
    ordered_entries.append((corrupt_name, dict(entries)[corrupt_name]))
    malformed = io.BytesIO()
    with zipfile.ZipFile(malformed, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, value in ordered_entries:
            archive.writestr(name, value)

    damaged = bytearray(malformed.getvalue())
    with zipfile.ZipFile(io.BytesIO(damaged)) as archive:
        info = archive.getinfo(corrupt_name)
        assert json.loads(archive.read("forest-project.json"))["format"] == "forest-project-v1"
        local_header = struct.unpack_from("<IHHHHHIIIHH", damaged, info.header_offset)
        assert local_header[0] == 0x04034B50
        data_offset = info.header_offset + 30 + local_header[-2] + local_header[-1]
        damaged[data_offset] ^= 1
    with zipfile.ZipFile(io.BytesIO(damaged)) as archive:
        with pytest.raises(zipfile.BadZipFile, match="Bad CRC-32"):
            archive.read(corrupt_name)

    projects_root = Path(os.environ["FOREST_DATA_DIR"]) / "projects"
    existing_directories = {path.name for path in projects_root.iterdir()}
    rejected = client.post(
        "/api/projects/import",
        files={"file": ("late-corrupt.zip", bytes(damaged), "application/zip")},
    )
    assert rejected.status_code == 400
    assert rejected.json()["detail"]["code"] == "INVALID_ARCHIVE"
    assert {path.name for path in projects_root.iterdir()} == existing_directories
    assert len(ok(client.get("/api/projects"))) == 1
    assert ok(client.get(f"/api/projects/{source['id']}"))["id"] == source["id"]

    imported = ok(client.post(
        "/api/projects/import",
        files={"file": ("valid-control.zip", exported.content, "application/zip")},
    ))
    for path, value in contents.items():
        readback = ok(client.get(
            f"/api/projects/{imported['id']}/file", params={"path": path}
        ))
        assert readback["content"] == value


def case_bzip2_and_lzma_corruption_return_invalid_archive_without_orphan_workspace(client, app):
    source = create(client)
    contents = {
        "code/00-before-corruption.bin": "valid member written before failure",
        "code/zz-corrupt.bin": "compressed archive probe " * 1000,
    }
    for path, value in contents.items():
        response = client.put(
            f"/api/projects/{source['id']}/file",
            json={"path": path, "content": value, "expected_revision": 0},
        )
        assert response.status_code == 200, response.text

    exported = client.post(f"/api/projects/{source['id']}/export", json={})
    assert exported.status_code == 200
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        entries = [(item.filename, archive.read(item.filename)) for item in archive.infolist()]

    corrupt_name = "files/code/zz-corrupt.bin"
    for method, corrupt_offset in ((zipfile.ZIP_BZIP2, 0), (zipfile.ZIP_LZMA, "middle")):
        ordered_entries = [(name, value) for name, value in entries if name != corrupt_name]
        ordered_entries.append((corrupt_name, dict(entries)[corrupt_name]))
        malformed = io.BytesIO()
        with zipfile.ZipFile(malformed, "w", compression=method) as archive:
            for name, value in ordered_entries:
                archive.writestr(name, value)

        damaged = bytearray(malformed.getvalue())
        with zipfile.ZipFile(io.BytesIO(damaged)) as archive:
            info = archive.getinfo(corrupt_name)
            header = struct.unpack_from("<IHHHHHIIIHH", damaged, info.header_offset)
            assert header[0] == 0x04034B50
            data_offset = info.header_offset + 30 + header[-2] + header[-1]
            offset = corrupt_offset if corrupt_offset != "middle" else max(1, info.compress_size // 2)
            damaged[data_offset + offset] ^= 0x80

        with zipfile.ZipFile(io.BytesIO(damaged)) as archive:
            with pytest.raises(OSError if method == zipfile.ZIP_BZIP2 else lzma.LZMAError):
                archive.read(corrupt_name)

        projects_root = Path(os.environ["FOREST_DATA_DIR"]) / "projects"
        existing_directories = {path.name for path in projects_root.iterdir()}
        rejected = client.post(
            "/api/projects/import",
            files={"file": ("late-corrupt-compressed.zip", bytes(damaged), "application/zip")},
        )
        assert rejected.status_code == 400
        assert rejected.json()["detail"]["code"] == "INVALID_ARCHIVE"
        assert {path.name for path in projects_root.iterdir()} == existing_directories
        assert len(ok(client.get("/api/projects"))) == 1
        assert ok(client.get(f"/api/projects/{source['id']}"))["id"] == source["id"]

    imported = ok(client.post(
        "/api/projects/import",
        files={"file": ("valid-control.zip", exported.content, "application/zip")},
    ))
    for path, value in contents.items():
        readback = ok(client.get(
            f"/api/projects/{imported['id']}/file", params={"path": path}
        ))
        assert readback["content"] == value


def case_owner_share_management(client, app):
    from fastapi.testclient import TestClient

    project = create(client)
    other = create(client)
    node = add_node(client, project)
    create_url = f"/api/projects/{project['id']}/share"
    base = create_url + "s"
    other_base = f"/api/projects/{other['id']}/shares"
    selection = {"node_ids": [node["id"]], "description": True}
    first, second = [ok(client.post(create_url, json=selection)) for _ in range(2)]
    target = f"{base}/{first['id']}"
    public = "/api/shares/" + first["token"]
    with TestClient(app) as local:
        assert local.get(base).status_code == 401
        local.cookies.clear()  # Trusted loopback responses bootstrap the owner cookie.
        assert local.delete(target).status_code == 401
    with TestClient(app, base_url="http://visitor.example", client=("198.51.100.12", 5000)) as visitor:
        assert ok(visitor.get(public))["read_only"]
        for headers in ({}, {"Authorization": "Bearer " + first["token"]}):
            assert visitor.get(base, headers=headers).status_code == 401
            assert visitor.delete(target, headers=headers).status_code == 401
        links = ok(client.get(base))
        assert {item["id"] for item in links} == {first["id"], second["id"]}
        assert all(set(item) == {"id", "created_at", "enabled"} and item["enabled"] for item in links)
        assert ok(client.get(other_base)) == []
        assert client.delete(f"{other_base}/{first['id']}").status_code == 404
        assert client.delete(f"{base}/missing").status_code == 404
        assert client.delete(target, headers={"origin": "https://evil.example"}).status_code == 403
        assert visitor.get(public).status_code == 200
        for _ in range(2):
            assert ok(client.delete(target)) == {"revoked": True}
        assert visitor.get(public).status_code == 404
        assert visitor.get("/api/shares/" + second["token"]).status_code == 200
        assert {item["id"]: item["enabled"] for item in ok(client.get(base))} == {
            first["id"]: False, second["id"]: True,
        }


def case_visitors_shares_and_origin_denial(client, app):
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect
    p = create(client)
    n = add_node(client, p, instructions="private instructions")
    share = ok(client.post(f"/api/projects/{p['id']}/share", json={"node_ids": [n["id"]]}))
    with TestClient(app, base_url="http://visitor.example", client=("198.51.100.12", 5000)) as visitor:
        assert visitor.get("/api/projects").status_code == 401
        assert visitor.post(f"/api/nodes/{n['id']}/run", json={}).status_code == 401
        assert visitor.get("/api/providers").status_code == 401
        shared = ok(visitor.get("/api/shares/" + share["token"]))
        assert shared["read_only"] and len(shared["nodes"]) == 1
        assert "private instructions" not in json.dumps(shared)
        with pytest.raises(WebSocketDisconnect) as blocked:
            with visitor.websocket_connect(f"/ws/projects/{p['id']}/terminal"):
                pytest.fail("Visitor terminal must not connect")
        assert blocked.value.code == 1008
    assert client.post("/api/projects", json={"name": "CSRF"}, headers={"origin": "https://evil.example"}).status_code == 403
    ok(client.delete("/api/shares/" + share["token"]))
    assert client.get("/api/shares/" + share["token"]).status_code == 404


def case_concurrent_provider_secrets(client, app):
    from threading import Barrier, BrokenBarrierError
    from unittest.mock import patch
    from services.api.db import Provider, Session

    path = Path(os.environ["FOREST_DATA_DIR"]).resolve() / "secrets.json"
    original_read = Path.read_text

    def overlap(first, second):
        reads = Barrier(2)

        def read_snapshot(file, *args, **kwargs):
            text = original_read(file, *args, **kwargs)
            if file == path:
                # Unlocked writers both start with the same snapshot. With
                # serialization the second reader waits for the first write.
                try:
                    reads.wait(timeout=0.5)
                except BrokenBarrierError:
                    pass
            return text

        with patch.object(Path, "read_text", read_snapshot), ThreadPoolExecutor(2) as pool:
            a, b = pool.submit(first), pool.submit(second)
            return ok(a.result()), ok(b.result())

    def create_provider(name):
        return client.post("/api/providers", json={
            "name": name, "base_url": "http://127.0.0.1:1/v1", "model": "test",
            "api_key": "dummy-" + name,
        })

    a, b = overlap(lambda: create_provider("a"), lambda: create_provider("b"))
    with Session() as session:
        ref_a = session.get(Provider, a["id"]).credential_ref
        ref_b = session.get(Provider, b["id"]).credential_ref
    assert ref_a and ref_b and ref_a != ref_b
    assert json.loads(path.read_text()) == {ref_a: "dummy-a", ref_b: "dummy-b"}

    # Simulate an interrupted write that still contains the key being retired.
    stale = path.parent / "secrets" / "store.tmp"
    stale.write_bytes(path.read_bytes())
    overlap(
        lambda: client.patch(f"/api/providers/{a['id']}", json={"api_key": "updated"}),
        lambda: client.post(f"/api/providers/{b['id']}/retire", json={}),
    )
    with Session() as session:
        assert session.get(Provider, a["id"]).credential_ref == ref_a
        assert session.get(Provider, b["id"]).credential_ref is None
    assert json.loads(path.read_text()) == {ref_a: "updated"}
    assert not stale.exists()
    assert path.stat().st_mode & 0o777 == 0o600

    # Two first keys for the same provider must share one committed reference.
    endpoint = f"/api/providers/{b['id']}"
    ok(client.post(endpoint + "/restore"))
    overlap(
        lambda: client.patch(endpoint, json={"api_key": "first"}),
        lambda: client.patch(endpoint, json={"api_key": "second"}),
    )
    with Session() as session:
        restored_ref = session.get(Provider, b["id"]).credential_ref
    saved = json.loads(path.read_text())
    assert set(saved) == {ref_a, restored_ref}
    assert saved[restored_ref] in {"first", "second"}


def case_provider_retirement_during_first_key_edit(client, app):
    from threading import Event
    from unittest.mock import patch
    from services.api import main
    from services.api.db import Provider, Session

    provider = ok(client.post("/api/providers", json={
        "name": "no key", "base_url": "http://127.0.0.1:1/v1", "model": "test",
    }))
    endpoint = f"/api/providers/{provider['id']}"
    loaded, edited = Event(), Event()
    references = main.provider_references

    def pause_after_lookup(session, ident):
        # Without the writer lock, the edit can commit after retirement
        # has already read a null credential reference.
        loaded.set()
        edited.wait(timeout=0.5)
        return references(session, ident)

    with patch.object(main, "provider_references", pause_after_lookup), ThreadPoolExecutor(1) as pool:
        retirement = pool.submit(client.post, endpoint + "/retire", json={})
        assert loaded.wait(timeout=5)
        ok(client.patch(endpoint, json={"api_key": "dummy-new"}))
        edited.set()
        ok(retirement.result())

    with Session() as session:
        row = session.get(Provider, provider["id"])
        assert (row.status == "retired") == (row.credential_ref is None)
        expected = {row.credential_ref: "dummy-new"} if row.credential_ref else {}
    assert json.loads((Path(os.environ["FOREST_DATA_DIR"]) / "secrets.json").read_text()) == expected


def case_real_provider_failure_and_local_host(client, app):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    provider = ok(client.post("/api/providers", json={"name": "Intentionally unavailable endpoint", "kind": "openai", "base_url": f"http://127.0.0.1:{port}/v1", "model": "test-no-model", "api_key": "TEST_ONLY_SECRET", "config": {"timeout": 1}}))
    configured=ok(client.post('/api/projects',json={'name':'Explicit provider selection','config':{'provider_id':provider['id']}}))
    assert configured['config']['provider_id']==provider['id']
    assert "api_key" not in provider and provider["has_key"]
    response = client.post(f"/api/providers/{provider['id']}/test")
    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "PROVIDER_CONNECTION_FAILED"
    listed = ok(client.get("/api/providers"))
    assert listed[0]["status"] == "failed" and "TEST_ONLY_SECRET" not in json.dumps(listed)
    hosts = ok(client.get("/api/hosts"))
    assert ok(client.post(f"/api/hosts/{hosts[0]['id']}/test"))["connected"] is True
    system = ok(client.get("/api/system"))
    assert system["model_connected"] is False and isinstance(system["gpu"], list)
    secrets_path = Path(os.environ["FOREST_DATA_DIR"]) / "secrets.json"
    assert secrets_path.stat().st_mode & 0o077 == 0


def case_evaluation_feedback_follows_declared_scope(client, app):
    from services.api.db import Session, TaskRun

    project = create(client)
    project_id = project["id"]
    with Session.begin() as session:
        run = TaskRun(project_id=project_id, request_id="selection-run", kind="experiment", status="completed")
        session.add(run)
        session.flush()
        feedback_id = run.id

    path = f"/api/projects/{project_id}/evaluation-protocols"
    selection = {"dataset": "selection-data", "dataset_version": "v1", "split": "validation"}
    confirmation = {"dataset": "fresh-confirmation-data", "dataset_version": "v2", "split": "held-out"}

    def revise(definition, previous=None, **fields):
        version = ({
            "protocol_id": previous["protocol_id"],
            "expected_protocol_revision": previous["revision"],
        } if previous else {})
        return ok(client.post(path, json={
            **version, "definition": definition, "classification": "independent_confirmation", **fields,
        }))

    original = revise(selection, feedback_run_ids=[feedback_id])
    assert original["classification"] == "adaptive"
    same_scope = revise({**selection, "metric": "error"}, previous=original, feedback_run_ids=[])
    assert same_scope["feedback_run_ids"] == [feedback_id]

    distinct = revise(confirmation, previous=same_scope)
    assert distinct["parent_version_id"] == same_scope["id"]
    assert distinct["classification"] == "independent_confirmation"
    assert distinct["feedback_run_ids"] == []

    node = add_node(client, project, config={
        "kind": "command", "command": [sys.executable, "-c", "print('fixture')"],
        "evaluation_protocol_version_id": distinct["id"],
    })
    queued = ok(client.post(f"/api/nodes/{node['id']}/run", json={"scope": "single"}))
    context = queued["config"]["evaluation_context"]
    assert context["protocol_version_id"] == distinct["id"]
    assert context["classification"] == "independent_confirmation"
    assert context["feedback_run_ids"] == []

    returned = revise(selection, previous=distinct)
    assert returned["classification"] == "adaptive"
    assert returned["feedback_run_ids"] == [feedback_id]
    unknown_version = revise({"dataset": "selection-data", "split": "validation"})
    assert unknown_version["feedback_run_ids"] == [feedback_id]
    explicit = revise(confirmation, previous=returned, feedback_run_ids=[feedback_id])
    assert explicit["classification"] == "adaptive"
    assert explicit["feedback_run_ids"] == [feedback_id]
    partial = revise({"dataset": "fresh-confirmation-data"}, previous=explicit)
    assert partial["feedback_run_ids"] == [feedback_id]

    historical = {row["id"]: row for row in ok(client.get(path))}
    assert historical[original["id"]]["feedback_run_ids"] == [feedback_id]
    assert historical[distinct["id"]]["feedback_run_ids"] == []


def case_incomplete_evaluation_scope_cannot_confirm(client, app):
    project = create(client)
    path = f"/api/projects/{project['id']}/evaluation-protocols"

    def register(definition, classification="independent_confirmation", **fields):
        return ok(client.post(path, json={
            "definition": definition, "classification": classification, **fields}))

    for definition in ({"dataset": "D"}, {"split": "test"},
                       {"dataset": "D", "split": "  "}, {"dataset": " ", "split": "test"}):
        version = register(definition)
        assert version["classification"] == "exploratory"
        assert version["feedback_run_ids"] == []
    for label in ("adaptive", "exploratory"):
        assert register({"dataset": "D"}, label)["classification"] == label
    assert client.post(path, json={"definition": {"dataset": "D"}, "classification": "unknown"}).status_code == 422


def case_legacy_incomplete_evaluation_binding(client, app):
    from services.api.db import Session
    from services.research_evolution.models import EvaluationProtocolVersion

    project = create(client)
    path = f"/api/projects/{project['id']}/evaluation-protocols"
    with Session.begin() as session:
        legacy = EvaluationProtocolVersion(project_id=project["id"], protocol_id="legacy", revision=1,
                                           name="Legacy", reason="Prior registration", definition={"dataset": "D"},
                                           classification="independent_confirmation")
        session.add(legacy)
    history = ok(client.get(path))
    node = add_node(client, project, config={
        "kind": "command", "command": [sys.executable, "-c", "print('fixture')"],
        "evaluation_protocol_version_id": history[0]["id"],
    })
    run = ok(client.post(f"/api/nodes/{node['id']}/run", json={"scope": "single"}))
    context = ok(client.get(f"/api/runs/{run['id']}"))["config"]["evaluation_context"]
    assert context["classification"] == "exploratory" and context["feedback_run_ids"] == []
    assert ok(client.get(path)) == history


def case_new_runs_under_an_older_protocol_version_keep_known_feedback(client, app):
    project = ok(client.post("/api/projects", json={
        "name": "Feedback on older versions", "goal": "Compare measured results", "budget": {"allow_paid": False}}))
    path = f"/api/projects/{project['id']}/evaluation-protocols"
    data = {"dataset": "same-data", "split": "heldout", "dataset_version": "v1"}

    def protocol(definition, **fields):
        return ok(client.post(path, json={
            "definition": definition, "classification": "independent_confirmation", **fields}))

    def launch(version):
        node = add_node(client, project, config={
            "kind": "command", "command": [sys.executable, "-c", "print('fixture')"],
            "evaluation_protocol_version_id": version["id"],
        })
        return ok(client.post(f"/api/nodes/{node['id']}/run", json={"scope": "single"}))

    original = protocol(data)
    other_data = protocol({**data, "dataset": "fresh-data"})
    incomplete = protocol({"dataset": "same-data"})
    first = launch(original)
    assert first["config"]["evaluation_context"]["classification"] == "independent_confirmation"
    revised = protocol(data, protocol_id=original["protocol_id"], expected_protocol_revision=1,
                       feedback_run_ids=[first["id"]])
    assert revised["classification"] == "adaptive"

    context = launch(original)["config"]["evaluation_context"]
    assert context["protocol_version_id"] == original["id"] and context["protocol_revision"] == 1
    assert context["classification"] == "adaptive"
    assert context["feedback_run_ids"] == [first["id"]]

    context = launch(other_data)["config"]["evaluation_context"]
    assert context["classification"] == "independent_confirmation" and context["feedback_run_ids"] == []

    # Neither a missing split nor an unrelated protocol ID establishes independence.
    for version in (incomplete, protocol({"dataset": "same-data"})):
        assert version["classification"] == "exploratory" and version["feedback_run_ids"] == []
        context = launch(version)["config"]["evaluation_context"]
        assert context["classification"] == "exploratory" and context["feedback_run_ids"] == []

    # Neither the saved version nor the run that came before the feedback changes.
    saved = {row["id"]: row for row in ok(client.get(path))}[original["id"]]
    assert saved["classification"] == "independent_confirmation" and saved["feedback_run_ids"] == []
    earlier = ok(client.get(f"/api/runs/{first['id']}"))["config"]["evaluation_context"]
    assert earlier["classification"] == "independent_confirmation" and earlier["feedback_run_ids"] == []


def case_run_receipt_and_immutable_start_config(client, app):
    p = create(client)
    n = add_node(client, p, instructions="Original instructions", config={"kind": "command", "command": ["python", "-c", "print(1)"]})
    body = {"request_id": "same-launch", "scope": "single"}
    first = ok(client.post(f"/api/nodes/{n['id']}/run", json=body))
    second = ok(client.post(f"/api/nodes/{n['id']}/run", json=body))
    assert first["id"] == second["id"]
    ok(command(client, p, "edit_node", [n["id"]], instructions="Revised instructions"))
    actual = ok(client.get(f"/api/runs/{first['id']}"))
    assert actual["config"]["instructions"] == "Original instructions"
    assert actual["node_revision"] == 0
    assert ok(client.get(f"/api/nodes/{n['id']}"))["instructions"] == "Revised instructions"
    assert len(ok(client.get(f"/api/projects/{p['id']}/runs"))) == 1


def case_graph_apply_and_run_preserves_dag_dependencies(client, app):
    p = create(client)
    config = {"kind": "command", "command": ["python", "-c", "print(1)"]}
    first = add_node(client, p, config=config)
    second = add_node(client, p, config=config)
    ok(command(client, p, "add_dependency", source=first["id"], target=second["id"]))
    response = ok(client.post(f"/api/projects/{p['id']}/graph/commands", json={
        "request_id": "edit-and-run-dag", "expected_revision": graph(client, p)["revision"], "operation": "edit_node",
        "targets": [first["id"]], "params": {"instructions": "New controlled configuration"}, "run": True}))
    assert len(response["run_ids"]) == 2
    runs = {r["node_id"]: r for r in ok(client.get(f"/api/projects/{p['id']}/runs"))}
    assert runs[second["id"]]["dependencies"] == [runs[first["id"]]["id"]]
    assert runs[first["id"]]["node_revision"] == 1


def case_split_branch_root_stays_runnable(client, app):
    project = create(client)
    step = {"type": "experiment", "config": {"kind": "command", "command": ["python", "-c", "pass"], "timeout": 5}}

    def run_branch(*expected):
        branch, = graph(client, project)["branches"]
        assert branch["root_node_id"] == expected[0]
        runs = ok(client.post(f"/api/branches/{branch['id']}/run", json={}))["runs"]
        assert [run["node_id"] for run in runs] == list(expected)
        return runs

    root = add_node(client, project, config=step["config"])["id"]
    run_branch(root)
    split = ok(command(client, project, "split_node", [root], parts=[{"title": "First", **step}, {"title": "Second", **step}]))["graph"]
    steps = next(node for node in split["nodes"] if node["id"] == root)["split_into"]
    first, second = run_branch(*steps)
    assert second["dependencies"] == [first["id"]]
    ok(command(client, project, "undo"))
    run_branch(root)
    ok(command(client, project, "redo"))
    run_branch(*steps)


def case_pruned_branch_and_missing_inputs_block_scheduling(client, app):
    p = create(client)
    n = add_node(client, p, inputs=[{"path": "unavailable.csv"}])
    denied = client.post(f"/api/nodes/{n['id']}/run", json={})
    assert denied.status_code == 409 and denied.json()["detail"]["code"] == "INPUT_UNAVAILABLE"
    ok(command(client, p, "edit_node", [n["id"]], inputs=[]))
    ok(command(client, p, "prune_branch", branch_id=n["branch_id"]))
    denied = client.post(f"/api/nodes/{n['id']}/run", json={})
    assert denied.status_code == 409 and denied.json()["detail"]["code"] == "BRANCH_INACTIVE"
    assert ok(client.get(f"/api/projects/{p['id']}/runs")) == []


def case_step_inserted_before_branch_root_runs_first(client, app):
    project = create(client)
    config = {"kind": "command", "command": ["python", "-c", "pass"], "timeout": 5}

    def run_branch(*expected):
        branch, = graph(client, project)["branches"]
        runs = ok(client.post(f"/api/branches/{branch['id']}/run", json={}))["runs"]
        assert [run["node_id"] for run in runs] == list(expected)
        return runs

    root = add_node(client, project, config=config)["id"]
    run_branch(root)
    inserted = ok(command(client, project, "insert_before", [root], node={"title": "Prepare", "type": "experiment", "config": config}))["graph"]
    first = next(node["id"] for node in inserted["nodes"] if node["id"] != root)
    prepare, original = run_branch(first, root)
    assert original["dependencies"] == [prepare["id"]]
    ok(command(client, project, "undo"))
    run_branch(root)


def case_concurrent_launch_is_exactly_once(client, app):
    p = create(client)
    n = add_node(client, p, config={"kind": "command", "command": ["python", "-c", "print(1)"]})
    def launch(_):
        return client.post(f"/api/nodes/{n['id']}/run", json={"request_id": "same-concurrent-launch"})
    with ThreadPoolExecutor(max_workers=5) as pool:
        runs = [ok(response) for response in pool.map(launch, range(5))]
    assert len({run["id"] for run in runs}) == 1
    assert len(ok(client.get(f"/api/projects/{p['id']}/runs"))) == 1


def case_duplicate_retains_bindings_without_following_links(client, app):
    p = create(client)
    n = add_node(client, p, config={"kind": "command", "command": ["python", "-c", "print(1)"]})
    run = ok(client.post(f"/api/nodes/{n['id']}/run", json={"request_id": "to-copy"}))
    source_times = {
        "created_at": "2024-05-30T09:00:00+00:00",
        "started_at": "2024-05-30T09:01:12.125000+00:00",
        "finished_at": "2024-05-30T09:01:17.750000+00:00",
    }
    from services.api.db import Session, TaskRun
    with Session.begin() as session:
        source_run = session.get(TaskRun, run["id"])
        for field, value in source_times.items():
            setattr(source_run, field, value)
    fig = ok(client.post("/api/figures", json={"project_id": p["id"], "title": "Measured", "data": {"run_ids": [run["id"]]}}))
    root = Path(os.environ["FOREST_DATA_DIR"]) / "projects" / p["id"]
    private = root.parent / "outside.txt"
    private.write_text("outside project")
    (root / "secret.txt").symlink_to(private)
    copied = ok(client.post(f"/api/projects/{p['id']}/duplicate"))
    copied_run = ok(client.get(f"/api/projects/{copied['id']}/runs"))[0]
    copied_fig = ok(client.get("/api/figures", params={"project_id": copied["id"]}))[0]
    assert copied_fig["id"] != fig["id"] and copied_fig["data"]["run_ids"] == [copied_run["id"]]
    assert copied_run["status"] == "interrupted"
    assert {field: copied_run[field] for field in source_times} == source_times
    assert client.get(f"/api/projects/{copied['id']}/file", params={"path": "secret.txt"}).status_code == 404


def case_project_copy_preserves_run_mode(client, app):
    for mode in ("auto", "assisted", "manual"):
        source = ok(client.post("/api/projects", json={
            "name": f"{mode} mode copy",
            "goal": "Preserve the selected run mode",
            "mode": mode,
            "budget": {"allow_paid": False},
        }))

        duplicate = ok(client.post(f"/api/projects/{source['id']}/duplicate", json={}))
        assert duplicate["mode"] == mode
        assert ok(client.get(f"/api/projects/{duplicate['id']}"))["mode"] == mode

        archive = client.post(f"/api/projects/{source['id']}/export", json={})
        assert archive.status_code == 200
        with zipfile.ZipFile(io.BytesIO(archive.content)) as zipped:
            manifest = json.loads(zipped.read("forest-project.json"))
        assert manifest["project"]["mode"] == mode

        imported = client.post(
            "/api/projects/import",
            files={"file": ("forest-project.zip", archive.content, "application/zip")},
        )
        imported_project = ok(imported)
        assert imported_project["mode"] == mode
        assert ok(client.get(f"/api/projects/{imported_project['id']}"))["mode"] == mode

    legacy_source = ok(client.post("/api/projects", json={
        "name": "legacy archive mode",
        "goal": "Keep old archives compatible",
        "mode": "manual",
        "budget": {"allow_paid": False},
    }))
    archive = client.post(f"/api/projects/{legacy_source['id']}/export", json={})
    assert archive.status_code == 200
    with zipfile.ZipFile(io.BytesIO(archive.content)) as zipped:
        contents = {item.filename: zipped.read(item.filename) for item in zipped.infolist()}
    manifest = json.loads(contents["forest-project.json"])
    manifest["project"].pop("mode")
    contents["forest-project.json"] = json.dumps(manifest).encode()
    legacy_archive = io.BytesIO()
    with zipfile.ZipFile(legacy_archive, "w", zipfile.ZIP_DEFLATED) as zipped:
        for name, content in contents.items():
            zipped.writestr(name, content)
    imported_legacy = ok(client.post(
        "/api/projects/import",
        files={"file": ("legacy-project.zip", legacy_archive.getvalue(), "application/zip")},
    ))
    assert imported_legacy["mode"] == "assisted"


def case_duplicate_copy_failure_removes_partial_workspace(client, app):
    from unittest.mock import patch
    import services.api.main as api_main

    source = create(client)
    source_path = "code/duplicate-probe.txt"
    source_bytes = "copied payload from source"
    uploaded = client.put(
        f"/api/projects/{source['id']}/file",
        json={"path": source_path, "content": source_bytes, "expected_revision": 0},
    )
    assert uploaded.status_code == 200, uploaded.text

    projects_root = Path(os.environ["FOREST_DATA_DIR"]) / "projects"
    before_directories = {path.name for path in projects_root.iterdir() if path.is_dir()}
    real_copy2 = api_main.shutil.copy2
    copied_destinations = []

    def copy_then_fail(src, dst, *args, **kwargs):
        result = real_copy2(src, dst, *args, **kwargs)
        copied_destinations.append(str(dst))
        assert Path(dst).read_text() == source_bytes
        raise OSError("injected copy failure after a real file copy")

    with patch.object(api_main.shutil, "copy2", side_effect=copy_then_fail):
        with pytest.raises(OSError, match="injected copy failure after a real file copy"):
            client.post(f"/api/projects/{source['id']}/duplicate")

    assert len(copied_destinations) == 1
    assert {path.name for path in projects_root.iterdir() if path.is_dir()} == before_directories
    assert len(ok(client.get("/api/projects"))) == 1
    assert ok(client.get(f"/api/projects/{source['id']}/file", params={"path": source_path}))["content"] == source_bytes

    duplicate = ok(client.post(f"/api/projects/{source['id']}/duplicate"))
    copied = ok(client.get(f"/api/projects/{duplicate['id']}/file", params={"path": source_path}))
    assert copied["content"] == source_bytes
    assert len(ok(client.get("/api/projects"))) == 2


def case_invalid_import_modes_rejected_before_project_creation(client, app):
    source = create(client)
    exported = client.post(f"/api/projects/{source['id']}/export", json={})
    assert exported.status_code == 200
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        entries = {item.filename: archive.read(item.filename) for item in archive.infolist()}

    projects_root = Path(os.environ["FOREST_DATA_DIR"]) / "projects"
    existing_projects = {path.name for path in projects_root.iterdir()}
    for mode in ("operator", None, "x" * 21):
        manifest = json.loads(entries["forest-project.json"])
        manifest["project"]["mode"] = mode
        malformed = dict(entries)
        malformed["forest-project.json"] = json.dumps(manifest).encode()
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, contents in malformed.items():
                archive.writestr(name, contents)

        response = client.post(
            "/api/projects/import",
            files={"file": ("invalid-mode.zip", payload.getvalue(), "application/zip")},
        )
        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "INVALID_ARCHIVE"
        assert {path.name for path in projects_root.iterdir()} == existing_projects
        assert len(ok(client.get("/api/projects"))) == 1


def case_project_updates_validate_run_modes(client, app):
    project = create(client)
    for mode in ("auto", "assisted", "manual"):
        updated = ok(client.patch(f"/api/projects/{project['id']}", json={"mode": mode}))
        assert updated["mode"] == mode
        project = ok(client.get(f"/api/projects/{project['id']}"))
        assert project["mode"] == mode

    for mode in ("operator", None, 123, "x" * 21):
        before = ok(client.get(f"/api/projects/{project['id']}"))
        response = client.patch(
            f"/api/projects/{project['id']}",
            json={"mode": mode, "expected_revision": before["revision"]},
        )
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "INVALID_MODE"
        after = ok(client.get(f"/api/projects/{project['id']}"))
        assert after["mode"] == before["mode"]
        assert after["revision"] == before["revision"]


def case_actual_terminal(client, app):
    p = create(client)
    with client.websocket_connect(f"/ws/projects/{p['id']}/terminal") as terminal:
        terminal.send_text("printf '__FOREST_%s__\\n' EXECUTED\n")
        text = ""
        for _ in range(30):
            text += terminal.receive_text()
            if "__FOREST_EXECUTED__" in text:
                break
        assert "__FOREST_EXECUTED__" in text
        terminal.send_text("FOREST_RECONNECT_VALUE=7391\n")
        terminal.send_text("printf '__STORED_%s__\\n' $FOREST_RECONNECT_VALUE\n")
        for _ in range(30):
            if "__STORED_7391__" in terminal.receive_text(): break
        else: raise AssertionError('Shell variable was not set')
    with client.websocket_connect(f"/ws/projects/{p['id']}/terminal") as terminal:
        terminal.send_text("printf '__RECONNECTED_%s__\\n' $FOREST_RECONNECT_VALUE\n")
        text=''
        for _ in range(30):
            text+=terminal.receive_text()
            if '__RECONNECTED_7391__' in text: break
        assert '__RECONNECTED_7391__' in text
        terminal.send_text('{"action":"close"}')


def case_project_delete_closes_terminal_and_processes(client, app):
    import shlex
    import time
    import psutil

    project = create(client)
    data_dir = Path(os.environ['FOREST_DATA_DIR'])
    child_pid_path = data_dir / 'terminal-child.pid'
    child_done_path = data_dir / 'terminal-child-done'
    child_code = (
        "import os, signal, time; "
        "signal.signal(signal.SIGHUP, signal.SIG_IGN); "
        f"open({str(child_pid_path)!r}, 'w').write(str(os.getpid())); "
        "print('__TERMINAL_CHILD_STARTED__', flush=True); "
        "time.sleep(0.6); "
        "print('__TERMINAL_CHILD_STILL_RUNNING__', flush=True); "
        "time.sleep(30); "
        f"open({str(child_done_path)!r}, 'w').write('completed')"
    )

    with client.websocket_connect(f"/ws/projects/{project['id']}/terminal") as terminal:
        terminal.send_text(f"{shlex.quote(sys.executable)} -c {shlex.quote(child_code)} &\n")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not child_pid_path.exists():
            time.sleep(0.01)
        assert child_pid_path.is_file(), 'Terminal child process did not start'

        terminal.send_text("printf '__TERMINAL_SHELL_READY__\\n'\n")
        output = ''
        deadline = time.monotonic() + 5
        while '__TERMINAL_SHELL_READY__' not in output and time.monotonic() < deadline:
            output += terminal.receive_text()
        assert '__TERMINAL_SHELL_READY__' in output, 'Terminal shell did not remain interactive'

        ok(client.delete(f"/api/projects/{project['id']}"))
        assert client.get(f"/api/projects/{project['id']}").status_code == 404
        close_event = terminal.receive()
        assert close_event['type'] == 'websocket.close', (
            f"Terminal did not receive a close event after project deletion: {close_event}"
        )

    child_pid = int(child_pid_path.read_text())
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        try:
            child = psutil.Process(child_pid)
            if child.status() == psutil.STATUS_ZOMBIE:
                break
        except psutil.NoSuchProcess:
            break
        time.sleep(0.02)
    else:
        pytest.fail(f'Terminal child process {child_pid} survived project deletion')
    assert not child_done_path.exists(), 'Terminal child continued after project deletion'


def case_terminal_run_controls_do_not_signal_retained_processes(client, app):
    import signal
    import time
    import psutil
    from research.agents.processes import ManagedProcesses
    from services.api.db import Session, TaskRun

    p = create(client)
    n = add_node(client, p, config={"kind": "command", "command": [sys.executable, "-c", "pass"]})
    run = ok(client.post(f"/api/nodes/{n['id']}/run", json={"request_id": "retained-process-controls"}))
    output = Path(os.environ['FOREST_DATA_DIR']) / 'projects' / p['id'] / run['output_path']
    manager = ManagedProcesses(output / 'workspace')
    process = manager.start([sys.executable, '-c', 'import time; time.sleep(30)'])
    pid = process['pid']
    try:
        # A terminal database row can still have retained process receipts.
        with Session.begin() as session:
            row = session.get(TaskRun, run['id'])
            row.status = 'completed'
            row.pid = pid
            row.process_created = process['process_created']
        for action in ('pause', 'resume'):
            if action == 'resume':
                manager.signal_all(signal.SIGSTOP)
                deadline = time.monotonic() + 3
                while psutil.Process(pid).status() != psutil.STATUS_STOPPED and time.monotonic() < deadline:
                    time.sleep(.01)
                assert psutil.Process(pid).status() == psutil.STATUS_STOPPED
            response = client.post(f"/api/runs/{run['id']}/{action}", json={})
            assert response.status_code == 409
            assert response.json()['detail']['code'] == 'INVALID_RUN_STATE'
            time.sleep(.05)
            assert (psutil.Process(pid).status() == psutil.STATUS_STOPPED) == (action == 'resume')
            assert ok(client.get(f"/api/runs/{run['id']}"))['status'] == 'completed'

        with Session.begin() as session:
            row = session.get(TaskRun, run['id'])
            row.config = {**row.config, 'execution_backend': 'container'}
        for action in ('pause', 'resume'):
            response = client.post(f"/api/runs/{run['id']}/{action}", json={})
            assert response.status_code == 409
            assert response.json()['detail']['code'] == 'INVALID_RUN_STATE'
        assert not (output / '.forest-container-processes').exists()
        retried = ok(client.post(f"/api/runs/{run['id']}/retry", json={'request_id': 'explicit-retry'}))
        assert retried['id'] != run['id'] and retried['status'] == 'queued'
    finally:
        manager.cancel_all()
        deadline = time.monotonic() + 3
        while manager.inspect(process['process_id'])['status'] not in ('completed', 'failed', 'cancelled') and time.monotonic() < deadline:
            time.sleep(.02)


def case_provider_health_does_not_reuse_old_chat_success(client, app):
    from services.api.db import Session, Provider
    # No server listens on this reserved, freshly closed loopback socket.
    with socket.socket() as listener:
        listener.bind(('127.0.0.1',0)); port=listener.getsockname()[1]
    with Session.begin() as session:
        session.add(Provider(name='Offline after chat',kind='ollama',base_url=f'http://127.0.0.1:{port}',model='missing-model',status='connected'))
    report=ok(client.get('/api/system'))
    assert report['model_connected'] is False
    assert report['provider_status'][0]['last_chat_test']=='connected'
    assert report['provider_status'][0]['available'] is False


def case_project_time_budget_reserves_concurrent_runs(client, app):
    from services.api.db import Session, TaskRun

    project = ok(client.post('/api/projects', json={
        'name': 'Concurrent project time reservation',
        'goal': 'Ensure queued Workspace runs share the remaining project time.',
        'budget': {'max_runs': 20, 'seconds': 10, 'allow_paid': False},
    }))
    nodes = [
        add_node(client, project,
                 instructions=f'Concurrent budget node {index}',
                 config={'kind': 'command', 'command': [sys.executable, '-c', 'pass'], 'timeout': 8})
        for index in range(2)
    ]
    request_ids = [f'budget-reservation-{index}' for index in range(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(
            lambda pair: client.post(f"/api/nodes/{pair[0]['id']}/run", json={'request_id': pair[1]}),
            zip(nodes, request_ids),
        ))
    runs = [ok(response) for response in responses]
    assert sorted(run['config']['timeout'] for run in runs) == [2.0, 8.0]
    assert sorted(run['resource']['time_budget']['effective_total_timeout_seconds'] for run in runs) == [2.0, 8.0]
    assert all(run['resource']['time_budget']['project_budget_seconds_at_enqueue'] == 10 for run in runs)

    duplicate = ok(client.post(f"/api/nodes/{nodes[0]['id']}/run", json={'request_id': request_ids[0]}))
    assert duplicate['id'] == runs[0]['id']
    exhausted = client.post(f"/api/nodes/{nodes[0]['id']}/run", json={'request_id': 'budget-reservation-no-capacity'})
    assert exhausted.status_code == 409
    assert exhausted.json()['detail']['code'] == 'TIME_BUDGET_EXHAUSTED'

    # Once a reserved run ends early, its unused allocation is available again.
    longest = next(run for run in runs if run['config']['timeout'] == 8.0)
    with Session.begin() as session:
        row = session.get(TaskRun, longest['id'])
        row.status = 'completed'
        row.resource = {**row.resource, 'elapsed_seconds': 1.0}
    released = ok(client.post(f"/api/nodes/{nodes[0]['id']}/run", json={'request_id': 'budget-reservation-released-cap'}))
    assert released['config']['timeout'] == 7.0
    assert released['resource']['time_budget']['effective_total_timeout_seconds'] == 7.0


def case_selected_dependency_runs_defer_time_reservation(client, app):
    project = ok(client.post('/api/projects', json={
        'name': 'Deferred project time reservation',
        'goal': 'Reserve compute time when a selected dependency becomes runnable.',
        'budget': {'max_runs': 20, 'seconds': 10, 'allow_paid': False},
    }))
    config = {'kind': 'command', 'command': [sys.executable, '-c', 'pass'], 'timeout': 8}
    producer = add_node(client, project, instructions='Producer', config=config)
    consumer = add_node(client, project, instructions='Consumer', config=config)
    ok(command(client, project, 'add_dependency', source=producer['id'], target=consumer['id']))

    queued = ok(client.post(f"/api/nodes/{consumer['id']}/run", json={
        'request_id': 'deferred-budget-chain', 'scope': 'ancestors',
    }))
    runs = {run['node_id']: run for run in queued['runs']}
    first = runs[producer['id']]
    second = runs[consumer['id']]
    assert first['config']['timeout'] == 8.0
    assert first['resource']['time_budget']['reservation_state'] == 'held'
    assert second['config']['timeout'] == 8.0
    assert second['resource']['time_budget']['reservation_state'] == 'deferred'
    assert second['resource']['time_budget']['effective_total_timeout_seconds'] is None


def case_statistical_review_worker_rejects_unverified_rerun(client, app):
    from unittest.mock import patch

    from sqlalchemy import select

    from research.validation.review import CHECKS
    from services.api.common import project_dir
    from services.api.db import Review, Session
    from services.worker.execute import execute

    project_id = create(client)["id"]
    queued = ok(client.post(f"/api/projects/{project_id}/statistics/review", json={}))
    review = {"checks": [
        {"id": key, "status": "not_assessed", "finding": "No run supplied", "evidence": [], "resolution": question}
        for key, question in CHECKS.items()
    ], "reproducibility_status": "rerun_reviewed"}
    output = project_dir(project_id) / queued["output_path"] / "statistical_review.json"
    with patch("services.worker.execute.model_json", return_value=(review, None)) as model:
        with pytest.raises(ValueError, match="source-bound rerun comparison"):
            execute(queued["id"])
    assert '"rerun_comparisons": []' in model.call_args.args[1]
    assert not output.exists()
    with Session() as session:
        assert session.scalar(select(Review).where(Review.project_id == project_id)) is None

    review["reproducibility_status"] = "not_rerun"
    with patch("services.worker.execute.model_json", return_value=(review, None)):
        assert execute(queued["id"])["reproducibility_status"] == "not_rerun"
    assert json.loads(output.read_text())["reproducibility_status"] == "not_rerun"
    with Session() as session:
        saved = session.scalar(select(Review).where(Review.project_id == project_id))
        assert saved.data["reproducibility_status"] == "not_rerun"


def case_verifier_linked_to_active_producer_defers_when_budget_is_reserved(client, app):
    project = ok(client.post('/api/projects', json={
        'name': 'Verification dependency waits for reserved project time',
        'goal': 'Keep an automatically linked verifier queued until its producer completes.',
        'budget': {'max_runs': 20, 'seconds': 8, 'allow_paid': False},
    }))
    producer = ok(command(client, project, 'add_node', title='Producer', type='experiment', config={
        'kind': 'command', 'command': [sys.executable, '-c', 'pass'], 'timeout': 8,
    }))['graph']['nodes'][-1]
    verifier = ok(command(client, project, 'add_node', title='Check producer', type='verification', config={
        'kind': 'verification',
        'verification': {
            'producer_node_id': producer['id'],
            'checks': [{
                'id': 'rows', 'kind': 'csv_integrity', 'source': 'observations.csv',
                'required_columns': ['unit', 'value'], 'unique_by': ['unit'],
                'numeric_columns': ['value'],
            }],
        },
    }))['graph']['nodes'][-1]

    source = ok(client.post(f"/api/nodes/{producer['id']}/run", json={
        'request_id': 'verification-budget-producer',
    }))
    assert source['resource']['time_budget']['reservation_state'] == 'held'
    assert source['resource']['time_budget']['effective_total_timeout_seconds'] == 8

    dependent = ok(client.post('/api/verification/run', json={
        'project_id': project['id'], 'node_id': verifier['id'],
        'request_id': 'verification-budget-dependent',
    }))
    assert source['id'] in dependent['dependencies']
    assert dependent['status'] == 'queued'
    assert dependent['resource']['time_budget']['reservation_state'] == 'deferred'
    assert dependent['resource']['time_budget']['effective_total_timeout_seconds'] is None


def case_paused_container_resume_persists_elapsed_before_reconnect(client, app):
    import time
    from datetime import datetime, timedelta, timezone
    from unittest.mock import patch
    from services.api.db import Session, TaskRun

    project = create(client)
    ok(client.patch(f"/api/projects/{project['id']}", json={
        'budget': {'max_runs': 20, 'seconds': 3, 'allow_paid': False},
    }))
    node = add_node(client, project, config={
        'kind': 'command', 'command': [sys.executable, '-c', 'pass'], 'timeout': 10,
        'execution_backend': 'container',
    })
    run = ok(client.post(f"/api/nodes/{node['id']}/run", json={
        'request_id': 'container-pause-resume-accounting',
    }))
    with Session.begin() as session:
        row = session.get(TaskRun, run['id'])
        row.status = 'running'
        row.pid = 2**30  # The host executor is absent; the container adapter owns pause/resume.
        row.process_created = 1.0
        row.started_at = (datetime.now(timezone.utc) - timedelta(seconds=0.3)).isoformat()
        row.resource = {**row.resource, 'elapsed_seconds': 0.2, 'elapsed_before_attempt': 0.0}

    actions = []

    def container_control(config, output, action):
        actions.append(action)
        return {'status': 'paused' if action == 'pause' else 'running'}

    with patch('runners.container.control_container', side_effect=container_control):
        paused = ok(client.post(f"/api/runs/{run['id']}/pause", json={}))
        await_intervention(client, paused['intervention']['id'])
        paused = ok(client.get(f"/api/runs/{run['id']}"))
        assert paused['status'] == 'paused' and paused['pid'] is None
        assert paused['resource']['paused_live_attempt'] is True
        time.sleep(0.15)
        resumed = ok(client.post(f"/api/runs/{run['id']}/resume", json={}))
        await_intervention(client, resumed['intervention']['id'])
        resumed = ok(client.get(f"/api/runs/{run['id']}"))

    assert resumed['status'] == 'queued'
    assert resumed['resource']['elapsed_seconds'] >= 0.4
    assert 'paused_live_attempt' not in resumed['resource']
    assert resumed['resource']['container_reconnect_pending_dispatch'] is True
    # The external container stays paused until worker budget admission.
    assert actions == ['pause']
    time.sleep(0.15)
    from services.worker.scheduler import _elapsed_seconds_at
    with Session() as session:
        waiting_for_worker = session.get(TaskRun, run['id'])
        effective_elapsed = _elapsed_seconds_at(waiting_for_worker)
    assert effective_elapsed >= resumed['resource']['elapsed_seconds'] + 0.1


def case_paused_waiting_child_resume_defers_continue_until_worker_dispatch(client, app):
    import signal
    import time
    from datetime import datetime, timedelta, timezone
    from unittest.mock import patch
    from services.api.db import Session, TaskRun
    from services.worker.scheduler import _elapsed_seconds_at

    project = create(client)
    ok(client.patch(f"/api/projects/{project['id']}", json={
        'budget': {'max_runs': 20, 'seconds': 8, 'allow_paid': False},
    }))
    node = add_node(client, project, config={
        'kind': 'command', 'command': [sys.executable, '-c', 'pass'], 'timeout': 10,
    })
    run = ok(client.post(f"/api/nodes/{node['id']}/run", json={
        'request_id': 'waiting-live-child-pause-resume',
    }))
    with Session.begin() as session:
        row = session.get(TaskRun, run['id'])
        row.status = 'waiting'
        row.pid = None
        row.started_at = (datetime.now(timezone.utc) - timedelta(seconds=0.3)).isoformat()
        row.resource = {
            **row.resource,
            'elapsed_seconds': 0.1,
            'elapsed_before_attempt': 0.0,
            'elapsed_before_wait': 0.1,
            'waiting_started_at': time.time() - 0.2,
            'time_budget': {
                'requested_task_timeout_seconds': 10,
                'effective_total_timeout_seconds': 8,
                'reservation_state': 'held',
            },
        }

    class FakeManager:
        def __init__(self):
            self.status = 'running'
            self.signals = []

        def all(self):
            return [{'process_id': 'fixture-child', 'status': self.status}]

        def signal_all(self, signum):
            self.signals.append(signum)
            self.status = 'paused' if signum == signal.SIGSTOP else 'running'

    manager = FakeManager()
    with patch('research.execution.process_manager.process_manager', return_value=manager):
        paused = ok(client.post(f"/api/runs/{run['id']}/pause", json={}))
        await_intervention(client, paused['intervention']['id'])
        paused = ok(client.get(f"/api/runs/{run['id']}"))
        assert paused['status'] == 'paused'
        assert paused['resource']['paused_live_attempt'] is True
        time.sleep(0.1)
        resumed = ok(client.post(f"/api/runs/{run['id']}/resume", json={}))
        await_intervention(client, resumed['intervention']['id'])
        resumed = ok(client.get(f"/api/runs/{run['id']}"))

    assert resumed['status'] == 'queued'
    assert resumed['resource']['live_process_pending_dispatch'] is True
    assert 'paused_live_attempt' not in resumed['resource']
    assert manager.signals == [signal.SIGSTOP]
    time.sleep(0.1)
    with Session() as session:
        waiting_for_worker = session.get(TaskRun, run['id'])
        effective_elapsed = _elapsed_seconds_at(waiting_for_worker)
    assert effective_elapsed >= resumed['resource']['elapsed_seconds'] + 0.08


def case_retry_restores_requested_timeout_when_project_budget_is_removed(client, app):
    from services.api.db import Session, TaskRun

    project = ok(client.post('/api/projects', json={
        'name': 'Retry timeout after budget removal',
        'goal': 'Keep the requested task timeout when a project cap is removed.',
        'budget': {'max_runs': 20, 'seconds': 4, 'allow_paid': False},
    }))
    node = add_node(client, project, config={
        'kind': 'command', 'command': [sys.executable, '-c', 'pass'], 'timeout': 30,
    })
    run = ok(client.post(f"/api/nodes/{node['id']}/run", json={
        'request_id': 'budgeted-timeout-before-retry',
    }))
    assert run['config']['timeout'] == 4
    assert run['resource']['time_budget']['requested_task_timeout_seconds'] == 30
    with Session.begin() as session:
        session.get(TaskRun, run['id']).status = 'completed'

    ok(client.patch(f"/api/projects/{project['id']}", json={
        'budget': {'max_runs': 20, 'allow_paid': False},
    }))
    retried = ok(client.post(f"/api/runs/{run['id']}/retry", json={
        'request_id': 'budget-removed-retry',
    }))
    assert retried['id'] != run['id']
    assert retried['status'] == 'queued'
    assert retried['config']['timeout'] == 30


def case_duplicate_legacy_unsupported_mode_defaults_to_assisted(client, app):
    from services.api.db import Session, Project
    source = create(client)
    for legacy_mode in ('operator', '', 'AUTO'):
        with Session.begin() as session:
            session.get(Project, source['id']).mode = legacy_mode
        duplicate = ok(client.post(f"/api/projects/{source['id']}/duplicate"))
        assert duplicate['mode'] == 'assisted'
        assert ok(client.get(f"/api/projects/{duplicate['id']}"))['mode'] == 'assisted'
        assert ok(client.get(f"/api/projects/{source['id']}"))['mode'] == legacy_mode


def case_retry_refreshes_node_after_project_lock(client, app):
    from services.api.db import Session, Node
    from services.worker.scheduler import enqueue
    project = create(client)
    node = add_node(client, project, config={'kind': 'command', 'command': [sys.executable, '-c', 'pass']})
    with Session() as stale:
        old = stale.get(Node, node['id'])
        revision = old.revision
        with Session.begin() as editor:
            current = editor.get(Node, node['id'])
            current.revision += 1
            current.extra = {**current.extra, 'latest_run_id': 'current-run'}
            current.execution_status = 'completed'
        assert old.revision == revision
        retry = enqueue(stale, project['id'], 'command', old.config, 'stale-retry', old,
                        node_revision=revision)
        stale.commit()
        assert retry.node_revision == revision
    with Session() as session:
        current = session.get(Node, node['id'])
        assert current.revision == revision + 1
        assert current.extra['latest_run_id'] == 'current-run'
        assert current.execution_status == 'completed'



def case_launch_refreshes_execution_kind_after_project_lock(client, app):
    from services.api.db import Session, Node
    from services.worker.scheduler import enqueue_nodes, enqueue_selected

    for launch in ('single', 'selected'):
        project = create(client)
        nodes = [add_node(client, project, config={'kind': 'agent'}) for _ in range(2)]
        with Session() as pending:
            # Both nodes were read before the project lock, while an owner save
            # could still commit. Hold the stale identities through scheduling.
            cached = [pending.get(Node, node['id']) for node in nodes]
            with Session.begin() as editor:
                for node in nodes:
                    current = editor.get(Node, node['id'])
                    current.config = {'kind': 'command', 'command': [sys.executable, '-c', 'pass']}
                    current.revision += 1
            assert all(node.config['kind'] == 'agent' for node in cached)
            if launch == 'single':
                runs = enqueue_nodes(pending, nodes[0]['id'], request_id='fresh-kind')
            else:
                runs = enqueue_selected(pending, [node['id'] for node in nodes], request_id='fresh-kind')
            pending.commit()
            assert all(run.kind == run.config['kind'] == 'command' for run in runs)
            assert all(run.node_revision == node['revision'] + 1 for run in runs
                       for node in nodes if node['id'] == run.node_id)


def case_regenerated_run_output_does_not_inherit_file_tombstone_origin(client, app):
    from services.api.common import effective_file_origin
    from services.api.db import FileRevision, Session, TaskRun

    assert effective_file_origin('deleted', 'executor_measurement') == 'executor_measurement'
    assert effective_file_origin('renamed', 'executor_measurement') == 'executor_measurement'
    assert effective_file_origin('user_edited', 'executor_measurement') == 'user_edited'

    project = create(client)
    node = add_node(client, project, config={
        'kind': 'command', 'command': [sys.executable, '-c', 'pass'],
    })
    run = ok(client.post(f"/api/nodes/{node['id']}/run", json={
        'request_id': 'run-for-regenerated-output-provenance',
    }))
    relative = run['output_path'] + '/predictions.csv'
    root = Path(os.environ['FOREST_DATA_DIR']) / 'projects' / project['id']
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('measurement\n7\n')
    with Session.begin() as session:
        session.get(TaskRun, run['id']).status = 'completed'

    ok(client.delete(f"/api/projects/{project['id']}/file", params={'path': relative}))
    with Session() as session:
        tombstone = session.query(FileRevision).filter_by(
            project_id=project['id'], path=relative
        ).one()
        assert tombstone.origin == 'deleted'

    # Run output files are written directly, so this path leaves the retained
    # tombstone row untouched when the same artifact path reappears.
    path.write_text('measurement\n8\n')
    rows = ok(client.get(f"/api/data/{run['id']}/rows"))
    assert rows['origin'] == 'measured', rows


def case_data_rows_enforces_table_read_limits(client, app):
    import numpy as np
    import pyarrow as pa
    import pyarrow.parquet as pq

    from services.api.common import project_dir
    from services.api.db import Session, TaskRun

    project = create(client)
    with Session.begin() as session:
        run = TaskRun(project_id=project["id"], request_id="row-preview-limits", kind="experiment",
                      status="completed", output_path="runs/fixture")
        session.add(run)
        session.flush()
        run_id = run.id
    root = project_dir(project["id"])
    folder = root / "runs/fixture"
    folder.mkdir(parents=True)
    path = f"/api/data/{run_id}/rows"

    with (folder / "predictions.csv").open("wb") as output:
        output.write(b"name,value\n" + b"fixture,1234\n" * 700_000)
    oversized = ok(client.get(path, params={"limit": 1}), 413)["detail"]
    assert oversized["code"] == "TABLE_TOO_LARGE"
    assert "smaller" in oversized["suggestion"]

    parquet_path = folder / "predictions.parquet"
    chunk = pa.table({"label": ["long value " * 137 + str(i) for i in range(3250)]})
    with pq.ParquetWriter(parquet_path, chunk.schema, compression="gzip") as output:
        output.write_table(chunk)
        output.write_table(chunk)
    assert parquet_path.stat().st_size < 8 * 1024 * 1024
    with pq.ParquetFile(parquet_path) as reader:
        group_sizes = [reader.metadata.row_group(i).total_byte_size
                       for i in range(reader.metadata.num_row_groups)]
    assert max(group_sizes) < 8 * 1024 * 1024 < sum(group_sizes)
    response = ok(client.get(path, params={"path": "runs/fixture/predictions.parquet", "limit": 1}), 413)
    assert response["detail"]["code"] == "TABLE_TOO_LARGE"

    pq.write_table(pa.table({"score": np.zeros(1_000_001, dtype=np.int8)}), parquet_path)
    with pq.ParquetFile(parquet_path) as reader:
        assert sum(reader.metadata.row_group(i).total_byte_size
                   for i in range(reader.metadata.num_row_groups)) < 8 * 1024 * 1024
    response = ok(client.get(path, params={"path": "runs/fixture/predictions.parquet", "limit": 1}), 413)
    assert response["detail"]["code"] == "TABLE_TOO_LARGE"

    pq.write_table(pa.table({"label": ["Keep", "keep again", "discard"], "score": [1, 5, 10]}), parquet_path)
    view = ok(client.get(path, params={"path": "runs/fixture/predictions.parquet", "filter": "keep",
                                       "sort": "score", "descending": "true", "limit": 1}))
    assert view == {"columns": ["label", "score"], "rows": [{"label": "keep again", "score": 5}],
                    "total": 2, "origin": "measured"}


def case_data_rows_validates_csv_records_before_inference(client, app):
    from services.api.common import project_dir
    from services.api.db import Session, TaskRun

    project = create(client)
    with Session.begin() as session:
        run = TaskRun(project_id=project["id"], request_id="csv-record-width", kind="experiment",
                      status="completed", output_path="runs/fixture")
        session.add(run)
        session.flush()
        url = f"/api/data/{run.id}/rows"
    path = project_dir(project["id"]) / "runs/fixture/predictions.csv"
    path.parent.mkdir(parents=True)
    for malformed in (
        "sample_id,score\nA,0.9,0.1\n",
        "sample_id,score\nA,0.9\nB\n",
        'sample_id,"score",score\nA,0.9,0.1\n',
        'sample_id,score\nA,0.9\n" \t "\n',
        'sample_id,score\nA,0.9\n" \n\t "\n',
    ):
        path.write_text(malformed)
        detail = ok(client.get(url, params={"limit": 1}), 422)["detail"]
        assert detail["code"] == "TABLE_PARSE_FAILED"

    # Commas and newlines inside quoted fields are not column or row boundaries.
    for newline in (b'\n', b'\r\n', b'\r'):
        for bom in (b'', b'\xef\xbb\xbf'):
            # pandas' C reader requires the CR-only header to begin without
            # indentation; preserve its supported formats rather than changing it.
            sample_id = b'sample_id' if newline == b'\r' else b' sample_id'
            contents = bom + newline.join((
                b' \t', b'  ', sample_id + b',label,score',
                b'001,"a,b', b' \t', b'c",0.9',
                b' \t  ', b'002,,', b'',
            ))
            path.write_bytes(contents)
            result = ok(client.get(url))
            assert result["rows"] == [
                {sample_id.decode(): "001", "label": newline.decode().join(("a,b", " \t", "c")), "score": 0.9},
                {sample_id.decode(): "002", "label": None, "score": None},
            ]
            assert path.read_bytes() == contents

    # An EOF terminates the final record just as a newline does.
    for contents in (b'sample_id,score', b'\xef\xbb\xbfsample_id,score',
                     b'sample_id,score\n', b'\xef\xbb\xbf \t\nsample_id,score'):
        path.write_bytes(contents)
        result = ok(client.get(url))
        assert result["columns"] == ["sample_id", "score"]
        assert result["rows"] == []
        assert result["total"] == 0
        assert path.read_bytes() == contents


def case_zero_padded_csv_identifiers_survive_data_rows(client, app):
    from services.api.db import Session, TaskRun
    project = create(client)
    node = add_node(client, project, config={
        'kind': 'command', 'command': [sys.executable, '-c', 'pass'],
    })
    run = ok(client.post(f"/api/nodes/{node['id']}/run", json={
        'request_id': 'run-for-zero-padded-identifiers',
    }))
    relative = run['output_path'] + '/identifiers.csv'
    root = Path(os.environ['FOREST_DATA_DIR']) / 'projects' / project['id']
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        'postal_code,subject_id,serial,score,passed\n'
        '02108,000123,0000,9.5,True\n'
        '10001,000124,0007,10.5,False\n'
    )
    with Session.begin() as session:
        session.get(TaskRun, run['id']).status = 'completed'

    # The CSV bytes on disk keep the zeros; the readback must not corrupt them.
    assert '02108' in path.read_text()
    rows = ok(client.get(f"/api/data/{run['id']}/rows", params={'path': relative}))
    assert rows['columns'] == ['postal_code', 'subject_id', 'serial', 'score', 'passed']
    assert rows['rows'][0]['postal_code'] == '02108', rows
    assert rows['rows'][0]['subject_id'] == '000123', rows
    assert rows['rows'][0]['serial'] == '0000', rows
    assert rows['rows'][1]['postal_code'] == '10001', rows
    # Genuinely numeric and boolean columns keep their JSON types.
    assert rows['rows'][0]['score'] == 9.5 and rows['rows'][0]['passed'] is True, rows
    assert rows['rows'][1]['passed'] is False, rows
    # Numeric sort keeps numeric (not lexicographic) ordering: 10.5 > 9.5.
    sorted_rows = ok(client.get(f"/api/data/{run['id']}/rows", params={
        'path': relative, 'sort': 'score', 'descending': 'true',
    }))
    assert [row['score'] for row in sorted_rows['rows']] == [10.5, 9.5], sorted_rows


def case_large_integer_csv_cells_survive_data_rows(client, app):
    from services.api.db import Session, TaskRun

    project = create(client)
    node = add_node(client, project, config={
        'kind': 'command', 'command': [sys.executable, '-c', 'pass'],
    })
    run = ok(client.post(f"/api/nodes/{node['id']}/run", json={
        'request_id': 'run-for-large-integer-csv',
    }))
    relative = run['output_path'] + '/measurements.csv'
    root = Path(os.environ['FOREST_DATA_DIR']) / 'projects' / project['id']
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    content = (
        'measurement,representable,signed,long_integer,blank_induced,score\n'
        '9007199254740993,9007199254740992, -9007199254740993 ,100000000000000020,9007199254740993,9.5\n'
        '1.0,1.0,1.0,1.0,,10.5\n'
        '2.0,2.0,2.0,2.0,1.0,11.5\n'
        '3.0,3.0,3.0,100000000000000016,2.0,12.5\n'
    ).encode()
    path.write_bytes(content)
    with Session.begin() as session:
        session.get(TaskRun, run['id']).status = 'completed'

    rows = ok(client.get(f"/api/data/{run['id']}/rows", params={'path': relative}))
    assert rows['rows'][0]['measurement'] == '9007199254740993', rows
    assert rows['rows'][1]['measurement'] == '1.0', rows
    assert rows['rows'][0]['representable'] == 9007199254740992.0, rows
    assert rows['rows'][0]['signed'] == ' -9007199254740993 ', rows
    assert rows['rows'][0]['long_integer'] == '100000000000000020', rows
    assert rows['rows'][1]['long_integer'] == '1.0' and rows['rows'][2]['long_integer'] == '2.0', rows
    assert rows['rows'][3]['long_integer'] == '100000000000000016', rows
    assert rows['rows'][0]['blank_induced'] == '9007199254740993', rows
    assert rows['rows'][1]['blank_induced'] is None, rows
    assert rows['rows'][0]['score'] == 9.5 and rows['rows'][1]['score'] == 10.5, rows
    for expected in ('9007199254740993', '100000000000000020', '100000000000000016'):
        filtered = ok(client.get(f"/api/data/{run['id']}/rows", params={
            'path': relative, 'filter': expected,
        }))
        assert filtered['total'] == 1 and filtered['rows'][0]['long_integer' if expected != '9007199254740993' else 'measurement'] == expected, filtered
    assert path.read_bytes() == content


def case_raw_data_float_precision(client, app):
    import math
    import pandas as pd
    from services.api.db import Session, TaskRun

    project = create(client)
    node = add_node(client, project, config={
        'kind': 'command', 'command': [sys.executable, '-c', 'pass'],
    })
    run = ok(client.post(f"/api/nodes/{node['id']}/run", json={
        'request_id': 'run-for-float-precision',
    }))
    root = Path(os.environ['FOREST_DATA_DIR']) / 'projects' / project['id']
    directory = root / run['output_path']
    directory.mkdir(parents=True, exist_ok=True)
    values = [0.12345678901234567, 0.0000000000123456789, 1e-30, -1e-30]
    csv_path = directory / 'precise.csv'
    csv_path.write_text('value\n' + '\n'.join(map(repr, values)) + '\n')
    parquet_path = directory / 'precise.parquet'
    frame = pd.DataFrame({
        'value': values + [math.nan, math.inf, -math.inf],
        'label': ['001'] * 7,
        'when': [pd.Timestamp('2026-01-01')] * 7,
    })
    frame.to_parquet(parquet_path)
    with Session.begin() as session:
        session.get(TaskRun, run['id']).status = 'completed'

    for path in (csv_path, parquet_path):
        before = path.read_bytes()
        response = ok(client.get(f"/api/data/{run['id']}/rows", params={
            'path': path.relative_to(root).as_posix(),
        }))
        returned = [row['value'] for row in response['rows']]
        # CSV parsing has its own floating-point conversion. This checks that
        # JSON serialization preserves every bit of the parsed values.
        if path == csv_path:
            from services.api.common import infer_csv_column_types
            expected = infer_csv_column_types(pd.read_csv(path, dtype=str))['value'].tolist()
        else:
            expected = values
        assert returned[:4] == expected, returned
        assert returned[1] != 0 and returned[2] != 0 and returned[3] != 0
        if path == parquet_path:
            assert returned[4:] == [None, None, None], returned
            assert response['rows'][0]['label'] == '001'
            assert response['rows'][0]['when'] == 1767225600000
        assert path.read_bytes() == before

    page = ok(client.get(f"/api/data/{run['id']}/rows", params={
        'path': parquet_path.relative_to(root).as_posix(),
        'sort': 'value', 'descending': 'true', 'offset': 1, 'limit': 2,
    }))
    assert page['total'] == 7
    assert [row['value'] for row in page['rows']] == values[:2]


def case_run_output_keeps_utf8_character_split_at_page_boundary(client, app):
    project = create(client)
    node = add_node(client, project, config={
        'kind': 'command', 'command': [sys.executable, '-c', 'pass'],
    })
    run = ok(client.post(f"/api/nodes/{node['id']}/run", json={
        'request_id': 'run-for-utf8-chunk-boundary',
    }))
    path = Path(os.environ['FOREST_DATA_DIR']) / 'projects' / project['id'] / (run['output_path'] + '/stdout.txt')
    path.parent.mkdir(parents=True, exist_ok=True)

    def read_pages():
        # The Run Panel follows the returned byte cursor; page 1 uses the default 100000-byte limit.
        first = ok(client.get(f"/api/runs/{run['id']}/output", params={'offset': 0, 'limit': 100000}))
        second = ok(client.get(f"/api/runs/{run['id']}/output", params={'offset': first['offset'], 'limit': 100000}))
        return first['text'] + second['text']

    # 2-, 3- and 4-byte characters cut by the 100000-byte page limit must survive reassembly.
    for filler, character in ((99999, 'é'), (99999, '中'), (99998, '😀')):
        expected = 'a' * filler + character + 'b'
        path.write_bytes(expected.encode())
        text = read_pages()
        assert text == expected, f"{character!r} split across the page boundary: {text[-6:]!r}"
        assert '\ufffd' not in text

    # Invalid bytes are not a partial character: they must decode with replacement and the
    # cursor must advance past them so a polling reader is never stuck on the same page.
    path.write_bytes(b'a\xff\xfeb')
    page = ok(client.get(f"/api/runs/{run['id']}/output", params={'offset': 0, 'limit': 100000}))
    assert page['text'] == 'a\ufffd\ufffdb' and page['offset'] == 4

    # A still-growing file may end inside a character; the cursor stays on the character
    # start and the next poll returns it whole once the writer has finished the sequence.
    path.write_bytes(b'a\xe4\xb8')
    partial = ok(client.get(f"/api/runs/{run['id']}/output", params={'offset': 0, 'limit': 100000}))
    assert partial['text'] == 'a' and partial['offset'] == 1
    path.write_bytes(b'a\xe4\xb8\xadb')
    grown = ok(client.get(f"/api/runs/{run['id']}/output", params={'offset': partial['offset'], 'limit': 100000}))
    assert grown['text'] == '中b' and grown['offset'] == 5

    # A held-back prefix that turns out to be invalid is released once more bytes arrive,
    # so a polling reader is never stuck behind undecodable data.
    path.write_bytes(b'a\xe4')
    held = ok(client.get(f"/api/runs/{run['id']}/output", params={'offset': 0, 'limit': 100000}))
    assert held['text'] == 'a' and held['offset'] == 1
    path.write_bytes(b'a\xe4b')
    released = ok(client.get(f"/api/runs/{run['id']}/output", params={'offset': held['offset'], 'limit': 100000}))
    assert released['text'] == '\ufffdb' and released['offset'] == 3

    # A page limit smaller than the next character must still make progress, or a client
    # following the cursor would repeat the same request forever.
    for limit, content in ((1, 'é中b'), (2, '中😀b'), (3, '😀b'), (1, 'ab')):
        path.write_bytes(content.encode())
        pages, offset, text = [], 0, ''
        while True:
            page = ok(client.get(f"/api/runs/{run['id']}/output", params={'offset': offset, 'limit': limit}))
            pages.append((page['offset'], page['text']))
            text += page['text']
            assert page['offset'] > offset or not page['text'], f"cursor stalled at {offset} with limit={limit}: {pages}"
            if page['offset'] == offset:
                break
            offset = page['offset']
            if offset >= len(content.encode()):
                break
        assert text == content, f"limit={limit} reassembled {text!r}"
def case_figure_render_is_invalidated_after_data_or_style_edit(client, app):
    p = create(client)
    image_path = 'figures/current.png'
    ok(client.put(f"/api/projects/{p['id']}/file", json={"path": image_path, "content": "old rendered bytes"}))
    figure = ok(client.post('/api/figures', json={
        'project_id': p['id'], 'title': 'Current figure', 'status': 'ready_for_review',
        'data': {'kind': 'bar', 'metric': 'score', 'style': {'title': 'Old'},
                 'data': {'values': [1]}, 'visual_review_status': 'selected',
                 'outputs': {'png': image_path}},
    }))
    paper = ok(client.get(f"/api/papers/{p['id']}"))
    anchor = 'The measured result appears here.'
    source = paper['data']['source'].replace('Write the evidence-supported question here.', anchor)
    paper = ok(client.patch(f"/api/papers/{p['id']}", json={
        'expected_revision': paper['revision'], 'data': {'source': source},
    }))

    edited = ok(client.patch(f"/api/figures/{figure['id']}", json={
        'expected_revision': figure['revision'],
        'data': {**figure['data'], 'style': {'title': 'New'}, 'data': {'values': [2]},
                 'caption': 'New measured result.'},
    }))
    assert edited['status'] == 'needs_review'
    assert 'outputs' not in edited['data']
    assert 'visual_selection' not in edited['data']
    assert edited['data']['visual_review_status'] == 'stale'
    response = client.post(f"/api/papers/{p['id']}/figures", json={
        'expected_revision': paper['revision'], 'figure_id': figure['id'], 'anchor_text': anchor,
    })
    assert response.status_code == 409, response.text


def case_figure_json_type_change_invalidates_render(client, app):
    project = create(client)
    svg = 'figures/synthetic.svg'
    ok(client.put(f"/api/projects/{project['id']}/file", json={
        'path': svg, 'content': '<svg xmlns="http://www.w3.org/2000/svg"/>',
    }))
    rendered = {'outputs': {'svg': svg}, 'svg_path': svg,
                'visual_selection': {'path': svg}}
    figure = ok(client.post('/api/figures', json={
        'project_id': project['id'], 'title': 'Synthetic figure',
        'data': {'kind': 'bar', 'data': {'x': [1], 'y': [True]},
                 'visual_review_status': 'selected', **rendered},
    }))
    url = f"/api/figures/{figure['id']}"
    figure = ok(client.patch(url, json={
        'expected_revision': figure['revision'], 'status': 'ready_for_review',
    }))

    # Dictionary key order and numerically equal JSON numbers are not new render inputs.
    unchanged = ok(client.patch(url, json={
        'expected_revision': figure['revision'], 'data': {'data': {'y': [True], 'x': [1.0]}},
    }))
    assert unchanged['status'] == 'ready_for_review'
    assert unchanged['data']['visual_review_status'] == 'selected'
    assert all(unchanged['data'][key] == value for key, value in rendered.items())

    edited = ok(client.patch(url, json={
        'expected_revision': unchanged['revision'], 'data': {'data': {'x': [1], 'y': [1]}},
    }))
    persisted = ok(client.get(url))
    for actual in (edited, persisted):
        assert (type(actual['data']['data']['y'][0]), actual['status'],
                set(rendered) & actual['data'].keys()) == (int, 'needs_review', set())
        assert actual['data']['visual_review_status'] == 'stale'
        assert actual['revision'] == unchanged['revision'] + 1


def case_figure_json_type_change_persists_when_already_stale(client, app):
    project = create(client)
    original = {'kind': 'bar', 'data': {'y': [1, 0]}, 'visual_review_status': 'stale'}
    figure = ok(client.post('/api/figures', json={
        'project_id': project['id'], 'title': 'Unrendered figure',
        'data': original,
    }))
    url = f"/api/figures/{figure['id']}"
    figure = ok(client.patch(url, json={
        'expected_revision': figure['revision'], 'status': 'needs_review',
    }))
    edited = ok(client.patch(url, json={
        'expected_revision': figure['revision'], 'replace_data': True,
        'data': {**original, 'data': {'y': [True, False]}},
    }))
    persisted = ok(client.get(url))
    for actual in (edited, persisted):
        assert actual['data']['data']['y'][0] is True
        assert actual['data']['data']['y'][1] is False
        assert actual['status'] == 'needs_review'
        assert actual['revision'] == figure['revision'] + 1


def case_new_projects_inherit_default_run_mode(client, app):
    ok(client.patch('/api/settings', json={'default_mode': 'manual'}))
    inherited = ok(client.post('/api/projects', json={'name': 'Inherit configured mode'}))
    explicit = ok(client.post('/api/projects', json={
        'name': 'Keep explicit mode', 'mode': 'assisted',
    }))

    assert inherited['mode'] == 'manual'
    assert ok(client.get(f"/api/projects/{inherited['id']}"))['mode'] == 'manual'
    assert explicit['mode'] == 'assisted'


def case_first_settings_patch_preserves_defaults_and_unknown_fields(client, app):
    initial = ok(client.get('/api/settings'))
    assert initial == {'language': 'en', 'theme': 'light', 'retention_days': 30, 'default_mode': 'assisted'}
    saved = ok(client.patch('/api/settings', json={'retention_days': 14, 'extension': {'future': True}}))
    assert saved == {**initial, 'retention_days': 14, 'extension': {'future': True}}
    changed = ok(client.patch('/api/settings', json={'theme': 'dark'}))
    assert changed == {**saved, 'theme': 'dark'}
    assert ok(client.get('/api/settings')) == changed


def case_library_import_exports_books_with_persisted_publication_type(client, app):
    import httpx
    from pybtex.database import parse_string
    from research.literature import sources
    from services.api.db import Session, SourcePaper

    project = create(client)
    metadata = {
        "type": "edited-book", "title": ["An Edited Handbook"],
        "editor": [{"given": "Casey", "family": "Editor"}],
        "publisher": "Example Press", "published": {"date-parts": [[2024]]},
        "DOI": "10.1234/forest107", "URL": "https://doi.org/10.1234/forest107",
    }
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sources, "_get", lambda *args, **kwargs: httpx.Response(
            200, json={"message": metadata}))
        saved = ok(client.post("/api/library/import", json={
            "project_id": project["id"], "identifier": "10.1234/forest107",
        }))
    assert saved["data"]["type"] == "edited-book"
    with Session() as session:
        persisted = session.get(SourcePaper, saved["id"])
        assert persisted.data["type"] == "edited-book"
        assert persisted.data["editors"] == ["Casey Editor"]

    ok(client.post("/api/library/import", json={
        "project_id": project["id"],
        "paper": {"title": "A Journal Article", "type": "journal-article",
                  "authors": ["Alex Author"], "year": 2024,
                  "journal": "Example Journal", "volume": "12", "pages": "4-9"},
    }))
    response = client.get("/api/library/export-bibtex", params={"project_id": project["id"]})
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/x-bibtex")
    entries = parse_string(response.text, "bibtex").entries.values()
    by_title = {item.fields["title"]: item for item in entries}
    book = by_title["An Edited Handbook"]
    assert book.type == "book"
    assert book.fields["publisher"] == "Example Press"
    assert book.persons["editor"][0].last_names == ["Editor"]
    assert "journal" not in book.fields
    article = by_title["A Journal Article"]
    assert article.type == "article"
    assert article.fields["journal"] == "Example Journal"
    assert article.fields["volume"] == "12"
    assert article.fields["pages"] == "4-9"


def case_library_import_exports_crossref_proceedings_with_persisted_publication_type(client, app):
    import httpx
    from pybtex.database import parse_string
    from research.literature import sources
    from services.api.db import Session, SourcePaper

    project = create(client)
    metadata = {
        "type": "proceedings-article", "title": ["A Conference Paper"],
        "author": [{"given": "Alex", "family": "Researcher"}],
        "container-title": ["Proceedings of the Example Conference"],
        "published": {"date-parts": [[2024]]},
        "DOI": "10.1234/forest399", "URL": "https://doi.org/10.1234/forest399",
        "volume": "7", "issue": "2", "page": "10-18",
    }
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sources, "_get", lambda *args, **kwargs: httpx.Response(
            200, json={"message": metadata}))
        saved = ok(client.post("/api/library/import", json={
            "project_id": project["id"], "identifier": "10.1234/forest399",
        }))

    assert saved["data"]["type"] == "proceedings-article"
    assert saved["data"]["journal"] == "Proceedings of the Example Conference"
    with Session() as session:
        persisted = session.get(SourcePaper, saved["id"])
        assert persisted.data["type"] == "proceedings-article"
        assert persisted.data["journal"] == "Proceedings of the Example Conference"

    response = client.get("/api/library/export-bibtex", params={"project_id": project["id"]})
    assert response.status_code == 200, response.text
    entries = parse_string(response.text, "bibtex").entries.values()
    exported = next(item for item in entries if item.fields["title"] == "A Conference Paper")
    assert exported.type == "inproceedings"
    assert exported.fields["booktitle"] == "Proceedings of the Example Conference"
    assert "journal" not in exported.fields
    assert exported.persons["author"][0].last_names == ["Researcher"]
    assert exported.fields["year"] == "2024"
    assert exported.fields["doi"] == "10.1234/forest399"
    assert exported.fields["url"] == "https://doi.org/10.1234/forest399"
    assert exported.fields["volume"] == "7"
    assert exported.fields["number"] == "2"
    assert exported.fields["pages"] == "10-18"


def case_run_priority_rejects_invalid_values_without_side_effects(client, app):
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    from services.api.db import Event, EventSequence, Session

    project = create(client)
    node = add_node(client, project, config={"kind": "command", "command": [sys.executable, "-c", "pass"]})
    queued = ok(client.post(f"/api/nodes/{node['id']}/run", json={"scope": "single"}))
    run_url = f"/api/runs/{queued['id']}"
    ok(client.post(run_url + "/priority", json={"priority": 9}))

    def event_state():
        with Session() as session:
            cursor = session.get(EventSequence, project["id"]).sequence
            sequences = tuple(session.scalars(select(Event.sequence)
                .where(Event.project_id == project["id"]).order_by(Event.sequence)))
            return cursor, sequences

    before_run = ok(client.get(run_url))
    before_events = event_state()
    requests = TestClient(app, raise_server_exceptions=False)
    try:
        requests.cookies.update(client.cookies)
        responses = []
        for value in ("high", None, [], {}, True, False, 2.5, -2.5, "2.5"):
            response = requests.post(run_url + "/priority", json={"priority": value})
            responses.append((value, response, ok(client.get(run_url)), event_state()))
        for value in ("1.0000000000000001", "1e-400"):
            response = requests.post(
                run_url + "/priority", content=f'{{"priority":{value}}}',
                headers={"Content-Type": "application/json"},
            )
            responses.append((value, response, ok(client.get(run_url)), event_state()))
    finally:
        requests.close()
    assert all(response.status_code == 422 for _, response, _, _ in responses), [
        (value, response.status_code, response.json().get("detail")) for value, response, _, _ in responses
    ]
    for value, response, saved_run, saved_events in responses:
        detail = response.json()["detail"]
        assert detail["code"] == "INVALID_PRIORITY"
        assert detail["retryable"] is False
        assert "priority" in detail["message"]
        assert saved_run == before_run, value
        assert saved_events == before_events, value


def case_run_priority_preserves_integer_values_and_default(client, app):
    project = create(client)
    node = add_node(client, project, config={"kind": "command", "command": [sys.executable, "-c", "pass"]})
    queued = ok(client.post(f"/api/nodes/{node['id']}/run", json={"scope": "single"}))
    run_url = f"/api/runs/{queued['id']}"
    for body, expected in (
        ({"priority": -8}, -8),
        ({"priority": 9}, 9),
        ({"priority": "+12"}, 12),
        ({"priority": -4.0}, -4),
        ({}, 0),
    ):
        changed = ok(client.post(run_url + "/priority", json=body))
        saved = ok(client.get(run_url))
        assert changed["priority"] == saved["priority"] == expected
        assert type(changed["priority"]) is type(saved["priority"]) is int
        assert changed["status"] == saved["status"] == queued["status"] == "queued"

    for value, expected in (("-12e1", -120), ("1.250e2", 125), ("0e999999999999999999999", 0)):
        changed = ok(client.post(
            run_url + "/priority", content=f'{{"priority":{value}}}',
            headers={"Content-Type": "application/json"},
        ))
        saved = ok(client.get(run_url))
        assert changed["priority"] == saved["priority"] == expected
        assert type(changed["priority"]) is type(saved["priority"]) is int
        assert changed["status"] == saved["status"] == queued["status"] == "queued"

    skipped = ok(client.post(
        run_url + "/skip", content='{"priority":1.0000000000000001}',
        headers={"Content-Type": "application/json"},
    ))
    assert skipped["status"] == "skipped"
    assert skipped["priority"] == saved["priority"]


def case_graph_command_shape_validation(client, app):
    from fastapi.testclient import TestClient
    from services.api.db import Session, CommandReceipt, TaskRun
    from services.interventions.models import Intervention
    from sqlalchemy import func, select

    project = create(client)
    first = add_node(client, project)
    second = add_node(client, project)
    before = graph(client, project)
    bad = (
        [(op, {}) for op in ("add_dependency", "remove_dependency")]
        + [(op, {"patch": value}) for op in ("edit_node", "apply_instruction_patch")
           for value in (None, True, [], 3.5)]
        + [(op, {"node_ids": value}) for op in ("fork_branch", "clone_subtree")
           for value in (None, True, -1, 3.5)]
        + [("split_node", {"parts": value}) for value in (None, True, 0, 3.5, [None, {}])]
        + [("edit_node", {"branch_id": value}) for value in ([], {})]
        + [("add_dependency", {"source": first["id"], "target": value}) for value in ([], {})]
    )
    def side_effect_counts():
        with Session() as session:
            return tuple(session.scalar(select(func.count()).select_from(model))
                         for model in (CommandReceipt, Intervention, TaskRun))

    before_counts = side_effect_counts()
    # Keep the real HTTP 500 visible on the original implementation.
    requests = TestClient(app, raise_server_exceptions=False)
    try:
        requests.cookies.update(client.cookies)
        for operation, params in bad:
            for endpoint in ("preview", "commands"):
                response = requests.post(f"/api/projects/{project['id']}/graph/{endpoint}", json={
                    "request_id": str(uuid4()), "expected_revision": before["revision"],
                    "operation": operation, "targets": [first["id"]], "params": params, "run": False,
                })
                detail = ok(response, 422)["detail"]
                assert detail["code"] == "invalid_command"
                assert detail["retryable"] is False
                assert detail["field"].startswith("params.")
                assert graph(client, project) == before
                assert side_effect_counts() == before_counts
    finally:
        requests.close()
    # A valid dependency with two target IDs still previews and commits normally.
    valid = {"request_id": str(uuid4()), "expected_revision": before["revision"],
             "operation": "add_dependency", "targets": [first["id"], second["id"]], "params": {}, "run": False}
    ok(client.post(f"/api/projects/{project['id']}/graph/preview", json=valid))
    assert graph(client, project) == before
    result = ok(client.post(f"/api/projects/{project['id']}/graph/commands", json=valid))
    assert result["graph"]["revision"] == before["revision"] + 1
    assert any(edge["source"] == first["id"] and edge["target"] == second["id"] for edge in result["graph"]["edges"])


def case_invalid_task_kind_does_not_write_graph_or_enqueue(client, app):
    from sqlalchemy import func, select
    from services.api.db import CommandReceipt, Session, TaskRun
    from services.interventions.models import Intervention

    project = create(client)
    node = add_node(client, project, config={"kind": "command", "command": [sys.executable, "-c", "pass"]})
    before = graph(client, project)
    with Session() as session:
        counts = tuple(session.scalar(select(func.count()).select_from(model))
                       for model in (CommandReceipt, Intervention, TaskRun))
    for operation, params in [
        ("add_node", {"type": "experiment", "config": {"kind": "not_a_real_kind"}}),
        ("add_node", {"node": {"type": "experiment", "config": {"kind": "not_a_real_kind"}}}),
        ("edit_node", {"config": {"kind": "not_a_real_kind"}}),
        ("edit_node", {"patch": {"config": {"kind": "not_a_real_kind"}}}),
    ]:
        for endpoint in ("preview", "commands"):
            response = client.post(f"/api/projects/{project['id']}/graph/{endpoint}", json={
                "request_id": str(uuid4()), "expected_revision": before["revision"],
                "operation": operation, "targets": [node["id"]] if operation == "edit_node" else [],
                "params": params, "run": True,
            })
            assert ok(response, 422)["detail"]["code"] == "invalid_task_kind"
            assert graph(client, project) == before
    response = client.patch(f"/api/nodes/{node['id']}", json={"config": {"kind": "not_a_real_kind"}})
    assert ok(response, 422)["detail"]["code"] == "invalid_task_kind"
    assert graph(client, project) == before
    with Session() as session:
        assert tuple(session.scalar(select(func.count()).select_from(model))
                     for model in (CommandReceipt, Intervention, TaskRun)) == counts



def case_lineage_requires_a_run_identity_for_legacy_rows(client, app):
    from services.api.db import Node, Session, TaskRun

    project = create(client)
    node = add_node(client, project, config={"kind": "command", "command": ["true"]})
    with Session.begin() as session:
        actual = session.get(Node, node["id"])
        runs = []
        for score in (1, 99):
            run = TaskRun(project_id=project["id"], node_id=actual.id, branch_id=actual.branch_id,
                          request_id=f"legacy-lineage-{score}", status="completed",
                          node_revision=actual.revision, metrics={"score": score})
            session.add(run)
            session.flush()
            run.output_path = f"runs/{run.id}"
            runs.append(run.id)
        old, latest = runs
        # Older records may only contain latest_run_id. An explicit pointer can
        # identify a completed result; no pointer cannot identify either one.
        actual.extra = {"latest_run_id": latest, "results_current": True}

    def current(ident):
        [row] = ok(client.get(f"/api/runs/{ident}/lineage"))["runs"]
        return row["current"]

    assert current(old) is False
    assert current(latest) is True
    with Session.begin() as session:
        session.get(Node, node["id"]).extra = {"results_current": True}
    assert current(old) is False
    assert current(latest) is False


def case_lineage_tracks_inherited_reference_freshness(client, app):
    from services.api.common import project_dir
    from services.api.db import Session, TaskRun

    project = create(client)
    project_id = project["id"]
    branch_id = graph(client, project)["branches"][0]["id"]
    root = project_dir(project_id)
    source_path = "parent/data/train.csv"
    destination = "data/train.csv"
    source = root / source_path
    source.parent.mkdir(parents=True)
    source.write_text("sample,value\na,2\n")

    with Session.begin() as session:
        run = TaskRun(project_id=project_id, branch_id=branch_id,
                      request_id="inherited-lineage", status="completed",
                      config={"resolved_branch_references": [
                          {"source_path": source_path, "destination": destination, "source": "data"},
                      ]})
        session.add(run)
        session.flush()
        run.output_path = f"runs/{run.id}"
        run_id = run.id
        saved = root / run.output_path / "workspace" / destination
        saved.parent.mkdir(parents=True)
        saved.write_bytes(source.read_bytes())

    def freshness():
        [item] = ok(client.get(f"/api/runs/{run_id}/lineage"))["runs"][0]["source_freshness"]
        assert item["inherited_reference"] is True
        return item["status"], item["current"]

    assert freshness() == ("matches_working_file", True)
    source.write_text("sample,value\na,123\n")
    assert freshness() == ("working_file_changed", False)
    source.unlink()
    assert freshness() == ("missing_from_working_workspace", False)


def cleanup_observed_run(client):
    import datetime as dt
    from services.api.common import project_dir
    from services.api.db import Session, TaskRun
    from services.observation.files import sync_scopes, reconcile
    from services.observation.models import ObservationScope
    from sqlalchemy import select
    project = create(client)
    with Session.begin() as session:
        run = TaskRun(project_id=project['id'], request_id='cleanup-observed', kind='command',
                      status='completed', config={'remote': True},
                      finished_at=(dt.datetime.now(dt.timezone.utc)-dt.timedelta(days=90)).isoformat())
        session.add(run); session.flush()
        run.output_path = f'runs/{run.id}'
        run_id = run.id
        output = project_dir(project['id']) / run.output_path
        (output / 'workspace').mkdir(parents=True)
        (output / 'sentinel.txt').write_text('private output bytes')
        (output / 'workspace' / 'work.txt').write_text('private workspace bytes')
        sync_scopes(session, project['id'])
        session.flush()
        scope_ids = list(session.scalars(select(ObservationScope.id).where(ObservationScope.object_id == run_id)))
    for scope_id in scope_ids:
        reconcile(scope_id)
    return project, run_id, output, scope_ids


def case_cleanup_removes_observation_bytes(client, app):
    from sqlalchemy import select
    from services.api.db import Session, TaskRun
    from services.observation.models import ObservationScope, ObservedFile
    project, run_id, output, scope_ids = cleanup_observed_run(client)
    with Session() as session:
        assert len(scope_ids) == 3
        assert session.scalar(select(ObservedFile).where(ObservedFile.scope_id.in_(scope_ids),
                                                       ObservedFile.content.is_not(None))) is not None
    assert ok(client.post('/api/settings/cleanup', json={'days':30, 'project_id':project['id']})) == {'deleted_runs':1}
    assert not output.exists()
    with Session() as session:
        assert session.get(TaskRun, run_id) is None
        assert not list(session.scalars(select(ObservationScope).where(ObservationScope.id.in_(scope_ids))))
        assert not list(session.scalars(select(ObservedFile).where(ObservedFile.scope_id.in_(scope_ids))))
        assert session.scalar(select(ObservationScope).where(ObservationScope.kind=='project',
                                                            ObservationScope.project_id==project['id'])) is not None


def case_cleanup_failed_removal_retains_retry_identity(client, app):
    from unittest.mock import patch
    from sqlalchemy import select
    from services.api.db import Session, TaskRun
    from services.observation.models import ObservedFile
    project, run_id, output, scope_ids = cleanup_observed_run(client)
    # Deterministic filesystem denial, including when tests run as root.
    for failure in (PermissionError('fixture denial'), FileNotFoundError('missing child')):
        def denied(path, **kwargs):
            if not kwargs.get('ignore_errors'): raise failure
        with patch('services.api.main.shutil.rmtree', side_effect=denied):
            response = client.post('/api/settings/cleanup', json={'days':30, 'project_id':project['id']})
        detail = ok(response, 500)['detail']
        assert detail['code'] == 'CLEANUP_FAILED' and detail['retryable'] is True
    assert (output / 'sentinel.txt').read_text() == 'private output bytes'
    with Session() as session:
        assert session.get(TaskRun, run_id) is not None
        assert session.scalar(select(ObservedFile).where(ObservedFile.scope_id.in_(scope_ids),
                                                       ObservedFile.content.is_not(None))) is not None
    # A previous attempt can already have removed the directory before DB commit.
    import shutil
    shutil.rmtree(output)
    assert ok(client.post('/api/settings/cleanup', json={'days':30, 'project_id':project['id']})) == {'deleted_runs':1}
    with Session() as session:
        assert session.get(TaskRun, run_id) is None
        assert not list(session.scalars(select(ObservedFile).where(ObservedFile.scope_id.in_(scope_ids))))


def case_duplicate_public_pdf_import_keeps_only_the_saved_file(client, app):
    from threading import Barrier
    from unittest.mock import patch

    from services.api.common import project_dir

    project_id = create(client)["id"]
    folder = project_dir(project_id) / "library"
    original = pdf_bytes("Original public source")
    updated = pdf_bytes("Updated public source")
    payloads = iter([original, updated, updated])

    def download(url, target):
        target.write_bytes(next(payloads))
        return str(target)

    body = {"project_id": project_id, "identifier": "https://example.org/source.pdf"}
    with patch("research.literature.sources.download_pdf", side_effect=download) as downloader:
        saved = ok(client.post("/api/library/import", json=body))
        duplicate = ok(client.post("/api/library/import", json=body))
        assert downloader.call_count == 2
        assert duplicate == saved
        pdf = Path(saved["data"]["pdf_path"])
        assert pdf.parent == folder
        assert pdf.read_bytes() == original
        assert [p["text"] for p in saved["data"]["passages"]] == ["Original public source"]
        assert list(folder.glob("source-*.pdf")) == [pdf]

        # A failure before commit also must not leave an unreferenced PDF.
        with patch("services.api.resources.emit", side_effect=RuntimeError("fixture rollback")):
            with pytest.raises(RuntimeError, match="fixture rollback"):
                client.post("/api/library/import", json={
                    **body, "identifier": "https://example.org/another.pdf",
                })
        assert list(folder.glob("source-*.pdf")) == [pdf]

    ready = Barrier(2)

    def overlapping_download(url, target):
        target.write_bytes(updated)
        ready.wait(timeout=5)
        return str(target)

    def import_concurrently(_):
        return ok(client.post("/api/library/import", json={
            **body, "identifier": "https://example.org/overlapping.pdf",
        }))

    with patch("research.literature.sources.download_pdf", side_effect=overlapping_download):
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(import_concurrently, range(2))
    assert first == second
    assert set(folder.glob("source-*.pdf")) == {pdf, Path(first["data"]["pdf_path"])}
    assert not list(folder.glob(".import-*"))

def case_concurrent_research_config_edits(client, app):
    from threading import Barrier
    from unittest.mock import patch

    from services.api import research_runtime

    for secondary, update in (
        ("publication", {"datasets": 4}),
        ("objective", {"metric": "f1", "direction": "max"}),
    ):
        project = create(client)
        endpoint = f"/api/projects/{project['id']}"
        reads = Barrier(2)
        real_get = research_runtime.get

        def read_without_lock(*args, **kwargs):
            row = real_get(*args, **kwargs)
            # A reader that bypasses the project writer lock must see the
            # same snapshot as the other concurrent request.
            reads.wait(timeout=5)
            return row

        with patch.object(research_runtime, "get", side_effect=read_without_lock):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(client.patch, f"{endpoint}/publication", json={"accepted_papers": 16})
                second = pool.submit(client.patch, f"{endpoint}/{secondary}", json=update)
                first_result, second_result = ok(first.result(timeout=10)), ok(second.result(timeout=10))

        saved = ok(client.get(endpoint))
        assert saved["revision"] == project["revision"] + 2
        assert first_result["profile"]["accepted_papers"] == 16
        assert saved["config"]["publication_profile"]["accepted_papers"] == 16
        if secondary == "publication":
            assert sorted([first_result["revision"], second_result["revision"]]) == [
                project["revision"] + 1, project["revision"] + 2,
            ]
            assert saved["config"]["publication_profile"]["datasets"] == 4
        else:
            assert saved["config"]["objective"] == second_result
            assert second_result["metric"] == "f1"
            assert second_result["direction"] == "max"


def case_file_edit_invalidates_project_bound_node_results(client, app):
    import datetime as dt

    from services.api.common import project_dir
    from services.api.db import Node, Session, TaskRun

    project = create(client)
    endpoint = f"/api/projects/{project['id']}/file"
    ok(client.put(endpoint, json={"path": "data/input.txt", "content": "1"}))
    producer = add_node(client, project,
        config={"kind": "command", "command": ["python", "-c", "print(1)"]},
        inputs=[{"path": "data/input.txt", "project_scope": True, "destination": "input.txt"}])
    consumer = add_node(client, project)
    unrelated = add_node(client, project)
    ok(command(client, project, "add_dependency", source=producer["id"], target=consumer["id"]))

    with Session.begin() as session:
        for info in (producer, consumer, unrelated):
            node = session.get(Node, info["id"])
            run = TaskRun(project_id=project["id"], node_id=node.id, branch_id=node.branch_id,
                          kind="command", status="completed", request_id=str(uuid4()),
                          node_revision=node.revision, dependencies=[],
                          finished_at=dt.datetime.now(dt.timezone.utc).isoformat())
            session.add(run)
            session.flush()
            run.output_path = f"runs/{run.id}"
            output = project_dir(project["id"]) / run.output_path
            (output / "workspace").mkdir(parents=True)
            (output / "result.json").write_text('{"status": "completed"}')
            if info is producer:
                # The original run keeps its copied input snapshot.
                (output / "workspace" / "input.txt").write_text("1")
                (output / "metrics.json").write_text('{"score": 1}')
            node.execution_status = "completed"
            node.deliverable_status = "ready_for_review"
            node.outputs = [
                {"kind": "run", "id": run.id, "path": f"{run.output_path}/result.json", "project_scope": True},
                {"kind": "file", "path": f"{run.output_path}/metrics.json", "project_scope": True},
            ]
            node.extra = {**node.extra, "latest_run_id": run.id, "last_run_id": run.id,
                          "results_current": True, "needs_rerun": False, "result_revision": node.revision}
            info["run_id"] = run.id

    before = {node["id"]: node for node in graph(client, project)["nodes"]}
    assert before[producer["id"]]["results_current"] is True
    assert before[consumer["id"]]["results_current"] is True

    ok(client.put(endpoint, json={"path": "data/input.txt", "content": "99"}))

    after = {node["id"]: node for node in graph(client, project)["nodes"]}
    assert after[producer["id"]]["results_current"] is False
    assert after[producer["id"]]["needs_rerun"] is True
    assert after[producer["id"]]["deliverable_status"] == "needs_update"
    assert after[producer["id"]]["outputs"] == before[producer["id"]]["outputs"]
    assert after[producer["id"]].get("latest_run_id") == producer["run_id"]
    assert after[consumer["id"]]["results_current"] is False
    assert after[consumer["id"]]["needs_rerun"] is True
    assert after[unrelated["id"]] == before[unrelated["id"]]
    assert ok(client.get(f"/api/runs/{producer['run_id']}"))["status"] == "completed"
    snapshot = project_dir(project["id"]) / "runs" / producer["run_id"] / "workspace" / "input.txt"
    assert snapshot.read_text() == "1"
    assert (project_dir(project["id"]) / "data" / "input.txt").read_text() == "99"


def case_cleanup_invalidates_deleted_graph_results(client, app):
    import datetime as dt

    from services.api.common import project_dir
    from services.api.db import Node, Session, TaskRun

    project = create(client)
    producer = add_node(client, project)
    consumer = add_node(client, project)
    downstream = add_node(client, project)
    unrelated = add_node(client, project)
    ok(command(client, project, "add_dependency", source=producer["id"], target=consumer["id"]))
    ok(command(client, project, "add_dependency", source=consumer["id"], target=downstream["id"]))
    run_ids = []
    with Session.begin() as session:
        for info, finished, depends_on_previous in (
            (producer, "2000-01-01T00:00:00+00:00", False),
            (consumer, dt.datetime.now(dt.timezone.utc).isoformat(), True),
            (downstream, dt.datetime.now(dt.timezone.utc).isoformat(), True),
            (unrelated, dt.datetime.now(dt.timezone.utc).isoformat(), False),
        ):
            node = session.get(Node, info["id"])
            run = TaskRun(project_id=project["id"], node_id=node.id, branch_id=node.branch_id,
                          kind="command", status="completed", request_id=str(uuid4()),
                          node_revision=node.revision, dependencies=run_ids[-1:] if depends_on_previous else [], finished_at=finished)
            session.add(run)
            session.flush()
            run.output_path = f"runs/{run.id}"
            output = project_dir(project["id"]) / run.output_path
            output.mkdir(parents=True)
            (output / "result.txt").write_text("completed")
            node.execution_status = "completed"
            node.outputs = [
                {"kind": "run", "id": run.id, "path": f"{run.output_path}/result.json"},
                {"kind": "file", "path": f"{run.output_path}/result.txt"},
            ]
            node.extra = {**node.extra, "latest_run_id": run.id, "last_run_id": run.id, "results_current": True}
            run_ids.append(run.id)

    before = {node["id"]: node for node in graph(client, project)["nodes"]}
    assert before[producer["id"]]["results_current"] is True
    assert before[consumer["id"]]["results_current"] is True
    assert ok(client.post("/api/settings/cleanup", json={"project_id": project["id"], "days": 30})) == {"deleted_runs": 1}
    assert client.get(f"/api/runs/{run_ids[0]}").status_code == 404
    assert not (project_dir(project["id"]) / "runs" / run_ids[0]).exists()
    assert ok(client.get(f"/api/runs/{run_ids[1]}"))["dependencies"] == [run_ids[0]]

    after = {node["id"]: node for node in graph(client, project)["nodes"]}
    assert after[producer["id"]]["results_current"] is False
    assert after[consumer["id"]]["results_current"] is False
    assert after[downstream["id"]]["results_current"] is False
    assert after[unrelated["id"]] == before[unrelated["id"]]
    assert after[producer["id"]].get("latest_run_id") != run_ids[0]
    assert after[producer["id"]].get("last_run_id") != run_ids[0]
    assert after[producer["id"]]["outputs"] == []
    assert after[consumer["id"]]["outputs"] == before[consumer["id"]]["outputs"]


def case_library_pdf_rename_invalidates_passages(client, app):
    project = create(client)
    endpoint = f"/api/projects/{project['id']}"
    for name, text in [("source.pdf", "OLD MEASUREMENT 7"), ("corrected.pdf", "NEW MEASUREMENT 99")]:
        ok(client.post(endpoint + "/upload", params={"directory": "library"},
                       files={"file": (name, pdf_bytes(text))}))
    source = ok(client.post("/api/library/import", json={"project_id": project["id"],
                    "paper": {"title": "Rename", "pdf_path": "library/source.pdf"}}))
    library = f"/api/library/{source['id']}"
    ok(client.post(library + "/reindex"))
    assert "OLD MEASUREMENT 7" in str(ok(client.get(library + "/passages")))
    ok(client.post(endpoint + "/file/rename", json={"path": "library/source.pdf", "new_path": "library/archived.pdf"}))
    assert ok(client.get(library + "/passages")) == []
    ok(client.post(endpoint + "/file/rename", json={"path": "library/corrected.pdf", "new_path": "library/source.pdf"}))
    assert ok(client.get(library + "/passages")) == []
    ok(client.post(library + "/reindex"))
    passages = str(ok(client.get(library + "/passages")))
    assert "NEW MEASUREMENT 99" in passages and "OLD MEASUREMENT 7" not in passages
def case_paper_check_reads_citations_with_notes_and_stars(client, app):
    project = create(client)
    paper = ok(client.get(f"/api/papers/{project['id']}"))
    ok(client.patch(f"/api/papers/{paper['id']}", json={"data": {
        "source": r"\citep[see][p.~3]{noted,known} \citet*{starred} \cite{plain} \citep[e.g.][]{known}",
        "bibtex": "@article{known,title={Example}}"}}))
    issues = ok(client.post(f"/api/papers/{paper['id']}/check"))["issues"]
    assert sorted(issue["text"] for issue in issues if issue["kind"] == "missing_citation") == [
        "noted", "plain", "starred"]


def case_cleanup_invalidates_file_bound_manuscripts(client, app):
    from services.api.common import project_dir
    from services.api.db import PaperDocument, Session, TaskRun

    project_id = create(client)["id"]
    with Session.begin() as session:
        paths = {}
        for output_present in (True, False):
            run = TaskRun(project_id=project_id, kind="command", status="completed",
                          request_id=str(uuid4()), finished_at="2000-01-01T00:00:00+00:00")
            session.add(run)
            session.flush()
            run.output_path = f"runs/{run.id}"
            artifact = f"{run.output_path}/workspace/metrics.csv"
            paths[artifact] = True
            if output_present:
                paths[f"./{artifact}"] = True
                source = project_dir(project_id) / artifact
                source.parent.mkdir(parents=True)
                source.write_text("metric,value\naccuracy,0.9\n")
                sibling = f"{run.output_path}-retained/workspace/metrics.csv"
                paths[sibling] = False
                sibling_file = project_dir(project_id) / sibling
                sibling_file.parent.mkdir(parents=True)
                sibling_file.write_text("metric,value\naccuracy,0.8\n")
        papers = {}
        for path in paths:
            paper = PaperDocument(project_id=project_id, title="Cleanup fixture", status="compiled",
                                  data={"dependency_bindings": [{"source_kind": "file", "source_id": path,
                                                      "target_path": "/sections/results"}]})
            session.add(paper)
            session.flush()
            papers[path] = paper.id

    assert ok(client.post("/api/settings/cleanup", json={"project_id": project_id, "days": 30})) == {"deleted_runs": 2}
    for path, removed in paths.items():
        paper = ok(client.get(f"/api/papers/{papers[path]}"))
        assert (project_dir(project_id) / path).exists() is not removed
        assert paper["status"] == ("needs_update" if removed else "compiled")
        stale = paper["data"].get("stale_dependencies", [])
        assert [(entry["source_id"], entry["target_path"]) for entry in stale] == (
            [(path, "/sections/results")] if removed else []
        )


def case_equivalent_file_locators_share_invalidation(client, app):
    from services.api.db import Analysis, Session

    project_id = create(client)["id"]
    endpoint = f"/api/projects/{project_id}/file"
    paths = ["data/score.csv", "data/score.csv.old", "other/score.csv"]
    if os.name == "posix":
        paths.append("data\\score.csv")
    for path in paths:
        ok(client.put(endpoint, json={"path": path, "content": "score\n1\n"}))

    def binding(path):
        return {"dependency_bindings": [{"source_kind": "file", "source_id": path, "target_path": "/result"}]}

    spellings = ["./data/score.csv", "data//score.csv", "other/../data/score.csv"]
    analyses = {}
    for path in (*paths, *spellings):
        record = ok(client.post("/api/analyses", json={"project_id": project_id, "data": binding(path)}))
        stored = record["data"]["dependency_bindings"][0]["source_id"]
        assert stored == (path if path in paths else "data/score.csv")
        analyses[path] = record["id"]
        for replace in (True, False):
            record = ok(client.patch(f"/api/analyses/{record['id']}", json={"data": binding(path), "replace_data": replace}))
            assert record["data"] == binding(stored)
    with Session.begin() as session:
        # Records from before the locators were normalized keep the text the client sent.
        for path in spellings:
            legacy = Analysis(project_id=project_id, title="Legacy", data=binding(path))
            session.add(legacy)
            session.flush()
            analyses["legacy " + path] = legacy.id
    changes = (
        lambda: client.put(endpoint, json={"path": "data/score.csv", "content": "score\n99\n"}),
        lambda: client.post(endpoint + "/rename", json={"path": "data/score.csv", "new_path": "data/moved.csv"}),
        lambda: client.put(endpoint, json={"path": "data/score.csv", "content": "score\n1\n"}),
        lambda: client.delete(endpoint, params={"path": "data/score.csv"}),
    )
    for change in changes:
        for identifier in analyses.values():
            ok(client.patch(f"/api/analyses/{identifier}", json={"status": "available"}))
        ok(change())
        for path, identifier in analyses.items():
            record = ok(client.get(f"/api/analyses/{identifier}"))
            affected = path not in paths[1:]
            assert record["status"] == ("needs_update" if affected else "available"), path
            stale = record["data"].get("stale_dependencies", [])
            expected = path.removeprefix("legacy ") if path.startswith("legacy ") else "data/score.csv"
            assert [entry["source_id"] for entry in stale] == ([expected] if affected else []), path


def case_library_pdf_delete_invalidates_passages(client, app):
    project = create(client)
    endpoint = f"/api/projects/{project['id']}"
    sources = {}
    for folder in ("library/direct", "library/nested", "library/nested-sibling"):
        ok(client.post(endpoint + "/upload", params={"directory": folder},
                       files={"file": ("source.pdf", pdf_bytes("SYNTHETIC PDF TEXT"))}))
        source = ok(client.post("/api/library/import", json={"project_id": project["id"],
                    "paper": {"title": folder, "pdf_path": f"{folder}/source.pdf"}}))
        sources[folder] = source["id"]
        library = f"/api/library/{source['id']}"
        ok(client.post(library + "/reindex"))
        assert "SYNTHETIC PDF TEXT" in str(ok(client.get(library + "/passages")))

    for target in ("library/direct/source.pdf", "library/nested"):
        ok(client.delete(endpoint + "/file", params={"path": target}))

    for folder in ("library/direct", "library/nested"):
        assert client.get(endpoint + "/download", params={"path": f"{folder}/source.pdf"}).status_code == 404
        assert ok(client.get(f"/api/library/{sources[folder]}/passages")) == []

    comparison = ok(client.post("/api/library/compare", json={"ids": list(sources.values())}))
    assert {paper["title"]: paper["reading_scope"] for paper in comparison["papers"]} == {
        "library/direct": "metadata/abstract",
        "library/nested": "metadata/abstract",
        "library/nested-sibling": "fulltext",
    }
    sibling = sources["library/nested-sibling"]
    assert "SYNTHETIC PDF TEXT" in str(ok(client.get(f"/api/library/{sibling}/passages")))


def case_library_pdf_patch_invalidates_passages(client, app):
    from services.api.common import project_dir
    from services.api.db import Session, SourcePassage
    from sqlalchemy import select

    project = create(client)
    library_dir = project_dir(project["id"]) / "library"
    library_dir.mkdir(parents=True, exist_ok=True)
    (library_dir / "one.pdf").write_bytes(pdf_bytes("First evidence"))
    (library_dir / "two.pdf").write_bytes(pdf_bytes("Second evidence"))

    source = ok(client.post("/api/library/import", json={
        "project_id": project["id"],
        "paper": {"title": "Original source", "pdf_path": "library/one.pdf"},
    }))
    library = f"/api/library/{source['id']}"
    ok(client.post(library + "/reindex"))
    initial_passages = ok(client.get(library + "/passages"))
    assert [row["data"]["text"] for row in initial_passages] == ["First evidence"]
    assert initial_passages[0]["data"]["source_file"] == "one.pdf"
    original_key = ok(client.get(library))["data"]["citation_key"]

    # Metadata-only edit control: passages and fulltext reading_scope stay intact.
    ok(client.patch(library, json={"title": "Renamed source", "data": {"notes": "metadata only"}}))
    after_meta = ok(client.get(library + "/passages"))
    assert [row["data"]["text"] for row in after_meta] == ["First evidence"]
    assert ok(client.get(library))["data"]["reading_scope"] == "fulltext"

    # Changing the effective pdf_path must invalidate normalized passage rows and cached fulltext scope.
    patched = ok(client.patch(library, json={"data": {"pdf_path": "library/two.pdf"}}))
    assert patched["data"]["citation_key"] == original_key
    assert patched["data"]["passages"] == []
    assert patched["data"]["reading_scope"] == "metadata/abstract"
    assert ok(client.get(library + "/passages")) == []
    with Session() as session:
        rows = [
            row for row in session.scalars(select(SourcePassage).where(
                SourcePassage.project_id == project["id"]))
            if row.data.get("paper_id") == source["id"]
        ]
        assert rows == []

    # Subsequent reindex extracts the new backing PDF cleanly.
    ok(client.post(library + "/reindex"))
    reindexed_passages = ok(client.get(library + "/passages"))
    assert [row["data"]["text"] for row in reindexed_passages] == ["Second evidence"]
    assert reindexed_passages[0]["data"]["source_file"] == "two.pdf"
    assert ok(client.get(library))["data"]["reading_scope"] == "fulltext"



def case_resource_revisions_survive_project_roundtrips(client, app):
    project = create(client)
    idea = ok(client.post("/api/ideas", json={"project_id": project["id"], "title": "Revision fixture", "data": {"claim": "Original"}}))
    idea = ok(client.patch(f"/api/ideas/{idea['id']}", json={"expected_revision": 0, "data": {"claim": "Updated claim"}}))
    assert idea["revision"] == 1
    nodes = [add_node(client, project, inputs=[{"kind": "idea", "id": idea["id"], "project_id": project["id"], "revision": revision}]) for revision in (1, 0)]

    def check(copy, expected_revision):
        restored = ok(client.get("/api/ideas", params={"project_id": copy["id"]}))[0]
        assert restored["project_id"] == copy["id"]
        assert restored["revision"] == expected_revision
        assert restored["data"]["claim"] == "Updated claim"
        if copy["id"] != project["id"]:
            assert restored["id"] != idea["id"]
        for node in graph(client, copy)["nodes"]:
            ref = node["inputs"][0]
            assert ref["id"] == restored["id"] and ref["project_id"] == copy["id"]
            if copy["id"] != project["id"]:
                assert node["id"] not in {n["id"] for n in nodes}
            packet = ok(client.get(f"/api/nodes/{node['id']}/context"))
            material = next(m for m in packet["materials"] if m["kind"] == "idea_reference")
            assert material["available"]
            assert material["stale"] == (ref["revision"] != expected_revision)

    check(project, 1)
    copied = ok(client.post(f"/api/projects/{project['id']}/duplicate"))
    check(copied, 1)
    archive = client.post(f"/api/projects/{project['id']}/export", json={})
    assert archive.status_code == 200
    imported = ok(client.post("/api/projects/import", files={"file": ("project.zip", archive.content, "application/zip")}))
    check(imported, 1)
    check(project, 1)
    # Older archives have no revision: retain the existing zero default without
    # changing the historical revision pins stored in their node inputs.
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(archive.content)) as source, zipfile.ZipFile(output, "w") as target:
        for name in source.namelist():
            content = source.read(name)
            if name == "forest-project.json":
                manifest = json.loads(content)
                for rows in manifest.get("resources", {}).values():
                    for row in rows:
                        row.pop("revision", None)
                content = json.dumps(manifest).encode()
            target.writestr(name, content)
    legacy = ok(client.post("/api/projects/import", files={"file": ("legacy.zip", output.getvalue(), "application/zip")}))
    check(legacy, 0)

CASES = [name.removeprefix("case_") for name in list(globals()) if name.startswith("case_")]


@pytest.mark.parametrize("case", CASES)
def test_isolated_api_scenario(tmp_path, case):
    if case == "posix_backslash_file_revision_keys" and os.name != "posix":
        pytest.skip("Backslashes are filename characters only on POSIX")
    env = {**os.environ, "FOREST_DATA_DIR": str(tmp_path / "data"), "FOREST_DATABASE_URL": "sqlite:///" + str(tmp_path / "isolated.sqlite"),
           "FOREST_OWNER_TOKEN": "isolated-test-owner-token", "FOREST_MODEL": "", "PYTHONPATH": str(ROOT)}
    result = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--case", case], cwd=ROOT, env=env, capture_output=True, text=True, timeout=50)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "SCENARIO PASSED" in result.stdout


if __name__ == "__main__":
    from fastapi.testclient import TestClient
    from services.api.main import app
    selected = sys.argv[2]
    assert selected in CASES
    with TestClient(app) as client:
        globals()["case_" + selected](client, app)
    print("SCENARIO PASSED:", selected)
