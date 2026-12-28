import json
import sys
import uuid

from test_worker import actual_worker  # noqa: F401


def test_recreated_producer_does_not_satisfy_consumer_with_deleted_run(actual_worker):
    h = actual_worker
    project = h.request("POST", "/api/projects", json={
        "name": "Recreated producer " + str(uuid.uuid4())[:8],
        "goal": "Do not satisfy a consumer with a deleted producer run.",
        "budget": {"max_runs": 20, "seconds": 120, "allow_paid": False},
    })
    graph_path = f"/api/projects/{project['id']}/graph"

    def command(operation, params, targets=()):
        graph = h.request("GET", graph_path)
        return h.request("POST", graph_path + "/commands", json={
            "request_id": str(uuid.uuid4()),
            "expected_revision": graph["revision"],
            "operation": operation,
            "targets": list(targets),
            "params": params,
        })

    graph = h.request("GET", graph_path)
    branch_id = graph["branches"][0]["id"]
    producer_id = str(uuid.uuid4())
    identity = {"id": producer_id, "branch_id": branch_id, "type": "experiment"}
    command("add_node", {
        **identity,
        "title": "Original producer",
        "config": {"kind": "command", "timeout": 15, "command": [
            sys.executable, "-c", "from pathlib import Path; Path('score.txt').write_text('1')"
        ]},
    })
    producer = h.request("GET", f"/api/nodes/{producer_id}")
    original = h.launch(producer)
    assert h.terminal(original)["status"] == "completed"
    assert (h.output(original) / "workspace" / "score.txt").read_text() == "1"

    command("delete_node", {}, [producer_id])
    command("add_node", {
        **identity,
        "title": "Replacement producer",
        "config": {"kind": "command", "timeout": 15, "command": [
            sys.executable, "-c", "from pathlib import Path; Path('score.txt').write_text('99')"
        ]},
    })
    replacement = h.request("GET", f"/api/nodes/{producer_id}")
    assert replacement["revision"] == 0
    assert replacement["execution_status"] == "idle"
    assert not replacement.get("latest_run_id")

    consumer_id = str(uuid.uuid4())
    command("add_node", {
        "id": consumer_id,
        "branch_id": branch_id,
        "type": "analysis",
        "title": "Read producer score",
        "config": {"kind": "command", "timeout": 15, "command": [
            sys.executable, "-c",
            "import json; from pathlib import Path; Path('metrics.json').write_text(json.dumps({'score': int(Path('input.txt').read_text())}))",
        ]},
        "inputs": [{"node_id": producer_id, "path": "score.txt", "destination": "input.txt"}],
    })
    launch = h.client.post(f"/api/nodes/{consumer_id}/run", json={"request_id": str(uuid.uuid4()), "scope": "single"})
    assert launch.status_code == 409, launch.text
    assert launch.json()["detail"]["code"] == "INPUT_UNAVAILABLE"

    # A pure graph dependency (without a missing workspace file) also rejects
    # the deleted node's historical run in enqueue_selected.
    edge_consumer_id = str(uuid.uuid4())
    command("add_node", {
        "id": edge_consumer_id,
        "branch_id": branch_id,
        "type": "analysis",
        "title": "Edge dependent consumer",
        "config": {"kind": "command", "timeout": 15, "command": [sys.executable, "-c", "print('ok')"]},
    })
    command("add_dependency", {"source": producer_id, "target": edge_consumer_id})
    edge_launch = h.client.post(
        f"/api/nodes/{edge_consumer_id}/run",
        json={"request_id": str(uuid.uuid4()), "scope": "single"},
    )
    assert edge_launch.status_code == 409, edge_launch.text
    assert edge_launch.json()["detail"]["code"] == "INPUT_UNAVAILABLE"

    # Verification cannot bind the deleted node's historical run as the
    # recreated producer's current execution either.
    verification_body = {
        "project_id": project["id"],
        "command": [sys.executable, "-c", "from pathlib import Path; Path('score.txt').write_text('99')"],
        "timeout": 15,
        "verification": {
            "producer_node_id": producer_id,
            "checks": [{"id": "score-match", "kind": "byte_compare", "source": "score.txt", "repeat": "score.txt"}],
        },
    }
    verification_launch = h.client.post("/api/verification/run", json={
        **verification_body,
        "request_id": str(uuid.uuid4()),
    })
    assert verification_launch.status_code == 409, verification_launch.text
    assert verification_launch.json()["detail"]["code"] == "INPUT_UNAVAILABLE"

    # The deleted node's run remains preserved and usable as explicitly
    # selected historical material.
    historical = h.request("GET", f"/api/runs/{original['id']}")
    assert historical["status"] == "completed"
    assert (h.output(original) / "workspace" / "score.txt").read_text() == "1"
    historical_consumer_id = str(uuid.uuid4())
    command("add_node", {
        "id": historical_consumer_id,
        "branch_id": branch_id,
        "type": "analysis",
        "title": "Read explicit historical artifact",
        "config": {"kind": "command", "timeout": 15, "command": [
            sys.executable, "-c",
            "import json; from pathlib import Path; Path('metrics.json').write_text(json.dumps({'score': int(Path('input.txt').read_text())}))",
        ]},
        "inputs": [{"path": f"runs/{original['id']}/workspace/score.txt", "project_scope": True, "destination": "input.txt"}],
    })
    historical_consumer = h.launch({"id": historical_consumer_id})
    historical_finished = h.terminal(historical_consumer)
    assert historical_finished["status"] == "completed"
    assert json.loads((h.output(historical_finished) / "workspace" / "metrics.json").read_text())["score"] == 1

    # Once the replacement producer completes, downstream consumers and
    # verification bind to the replacement run and observe 99.
    live = h.launch({"id": producer_id})
    assert h.terminal(live)["status"] == "completed"
    assert (h.output(live) / "workspace" / "score.txt").read_text() == "99"

    downstream = h.launch({"id": consumer_id})
    assert downstream["dependencies"] == [live["id"]]
    finished = h.terminal(downstream)
    assert finished["status"] == "completed"
    assert json.loads((h.output(finished) / "workspace" / "metrics.json").read_text())["score"] == 99

    edge_downstream = h.launch({"id": edge_consumer_id})
    assert edge_downstream["dependencies"] == [live["id"]]
    assert h.terminal(edge_downstream)["status"] == "completed"

    verified = h.request("POST", "/api/verification/run", json={
        **verification_body,
        "request_id": str(uuid.uuid4()),
    })
    assert verified["dependencies"] == [live["id"]]
    assert h.terminal(verified)["status"] == "completed"
    verdict = h.request("GET", f"/api/runs/{verified['id']}/verification")
    assert verdict["producer_run_id"] == live["id"]
    assert verdict["verification_status"] == "accepted"
