"""Real HTTP API, database, durable worker, and operating-system processes.

No API, database, process, or timing mocks are used. All state lives beneath the
pytest temporary directory; production projects/providers are never touched.
"""
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
import uuid
from types import SimpleNamespace

import httpx
import psutil
import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKLOAD = ROOT / "scripts" / "test_worker_case.py"


def install_fake_docker(directory):
    """Install a small Docker CLI stand-in for worker lifecycle integration tests."""
    binary_dir = directory / "fake-docker-bin"
    state_dir = directory / "fake-docker-state"
    binary_dir.mkdir()
    state_dir.mkdir()
    docker = binary_dir / "docker"
    fake_docker_source = '''
import json, os, signal, subprocess, sys, time, uuid
from datetime import datetime, timezone
from pathlib import Path
import psutil

state_dir = Path(os.environ["FOREST_FAKE_DOCKER_STATE"])
args = sys.argv[1:]
action = args[0]

failing = state_dir / "failing-actions"
if failing.exists() and action in failing.read_text().split():
    print("Error: injected daemon stall", file=sys.stderr)
    sys.exit(1)

def state_path(ref):
    for path in state_dir.glob("*.json"):
        state = json.loads(path.read_text())
        if ref in (state["Id"], state["name"]):
            return path, state
    return None, None

def inspect(state):
    pid = state.get("pid")
    alive = False
    if pid:
        try:
            alive = psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            pass
    if state["State"]["Paused"] and alive:
        state["State"].update(Status="paused", Running=True)
    elif alive:
        state["State"].update(Status="running", Running=True, Paused=False)
    elif state["State"]["Status"] != "created":
        state["State"].update(Status="exited", Running=False, Paused=False, ExitCode=0)
    return {"Id": state["Id"], "Created": state["Created"], "Config": {"Labels": state["labels"]}, "State": state["State"]}

if action == "create":
    name = args[args.index("--name") + 1]
    labels = {}
    env = {}
    workspace = None
    for index, value in enumerate(args[:-1]):
        if value == "--label":
            key, item = args[index + 1].split("=", 1)
            labels[key] = item
        elif value == "--env":
            key, item = args[index + 1].split("=", 1)
            env[key] = item
        elif value == "--mount":
            workspace = args[index + 1].split("src=", 1)[1].split(",", 1)[0]
    command = args[args.index("forest-task:local") + 1:]
    ident = uuid.uuid4().hex
    state = {"Id": ident, "Created": datetime.now(timezone.utc).isoformat(), "name": name,
             "labels": labels, "env": env, "workspace": workspace, "command": command,
             "State": {"Status": "created", "Running": False, "Paused": False,
                       "StartedAt": "0001-01-01T00:00:00Z", "ExitCode": None}}
    (state_dir / (ident + ".json")).write_text(json.dumps(state))
    print(ident)
elif action == "inspect":
    path, state = state_path(args[1])
    if not state:
        print("Error: No such object", file=sys.stderr)
        sys.exit(1)
    print(json.dumps([inspect(state)]))
elif action == "start":
    path, state = state_path(args[1])
    if not state:
        print("Error: No such object", file=sys.stderr)
        sys.exit(1)
    process = subprocess.Popen(state["command"], cwd=state["workspace"], env={**state["env"], "PATH": os.environ.get("PATH", "")}, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    state["pid"] = process.pid
    state["State"].update(Status="running", Running=True, Paused=False, StartedAt=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
    path.write_text(json.dumps(state))
elif action in ("pause", "unpause", "stop"):
    path, state = state_path(args[-1])
    if not state:
        print("Error: No such object", file=sys.stderr)
        sys.exit(1)
    pid = state.get("pid")
    if pid:
        try:
            sig = signal.SIGSTOP if action == "pause" else signal.SIGCONT if action == "unpause" else signal.SIGTERM
            os.killpg(pid, sig)
        except ProcessLookupError:
            pass
    state["State"]["Paused"] = action == "pause"
    if action == "stop":
        state["State"].update(Status="exited", Running=False, Paused=False, ExitCode=143)
    path.write_text(json.dumps(state))
elif action == "logs":
    pass
else:
    print("Unsupported fake Docker action: " + action, file=sys.stderr)
    sys.exit(2)
'''
    docker.write_text("#!" + sys.executable + "\n" + fake_docker_source)
    docker.chmod(0o755)
    return binary_dir, state_dir


def wait_until(callback, timeout=20):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = callback()
        if last:
            return last
        time.sleep(0.1)
    raise AssertionError(f"Condition did not become true in {timeout}s; last={last!r}")


class Harness:
    def __init__(self, directory):
        self.directory = directory
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.env = {**os.environ, "FOREST_DATABASE_URL": f"sqlite:///{directory / 'integration.db'}", "FOREST_DATA_DIR": str(directory / "data"), "FOREST_MODEL": "", "FOREST_OWNER_TOKEN": "worker-test-owner", "FOREST_WORKER_CONCURRENCY": "2", "PYTHONPATH": str(ROOT), "PYTHONUNBUFFERED": "1"}
        self.worker = None
        self.api = None
        self.processes = []
        self.log_handles = []
        self.run_processes = []
        self.client = httpx.Client(base_url=self.base_url, timeout=12)

    def spawn(self, name, command):
        handle = (self.directory / (name + ".log")).open("ab")
        self.log_handles.append(handle)
        process = subprocess.Popen(command, cwd=ROOT, env=self.env, stdout=handle, stderr=subprocess.STDOUT, start_new_session=True)
        self.processes.append(process)
        return process

    def start_api(self):
        self.api = self.spawn("api", [sys.executable, "-m", "uvicorn", "services.api.main:app", "--host", "127.0.0.1", "--port", str(self.port)])
        def healthy():
            try:
                return self.client.get("/api/health").status_code == 200
            except httpx.TransportError:
                return False
        wait_until(healthy, 20)

    def start_worker(self):
        self.worker = self.spawn("worker", [sys.executable, "-m", "services.worker.main"])

    def stop(self, process):
        if process and process.poll() is None:
            process.terminate()
            process.wait(timeout=10)

    def request(self, method, path, **kwargs):
        response = self.client.request(method, path, **kwargs)
        assert response.is_success, f"{method} {path}: {response.status_code} {response.text}"
        return response.json()

    def control_request(self, path, **kwargs):
        """Await a confirmed lifecycle receipt before inspecting its effects."""
        accepted = self.request('POST', path, **kwargs)
        ident = accepted['intervention']['id']
        receipt = wait_until(lambda: (row if (row := self.request('GET',
            f"/api/interventions/{ident}"))['status'] == 'applied' else None), timeout=20)
        return {**self.request('GET', '/api/runs/'+accepted['id']), 'intervention': receipt}

    def project_node(self, seconds=3, child=False, budget=None, timeout=30):
        project = self.request("POST", "/api/projects", json={"name": "Worker integration " + str(uuid.uuid4())[:8], "goal": "Exercise actual worker lifecycle", "budget": budget or {"max_runs": 20, "seconds": 120, "allow_paid": False}})
        graph = self.request("GET", f"/api/projects/{project['id']}/graph")
        command = [sys.executable, str(WORKLOAD), "--seconds", str(seconds)]
        if child:
            command.append("--spawn-child")
        nid = str(uuid.uuid4())
        response = self.request("POST", f"/api/projects/{project['id']}/graph/commands", json={"request_id": str(uuid.uuid4()), "expected_revision": graph["revision"], "operation": "add_node", "targets": [], "params": {"id": nid, "branch_id": graph["branches"][0]["id"], "type": "experiment", "title": "Real process lifecycle", "config": {"kind": "command", "command": command, "timeout": timeout}}})
        node = next(n for n in response["graph"]["nodes"] if n["id"] == nid)
        return project, node

    def launch(self, node, request_id=None):
        return self.request("POST", f"/api/nodes/{node['id']}/run", json={"request_id": request_id or str(uuid.uuid4()), "scope": "single"})

    def run(self, run):
        return self.request("GET", f"/api/runs/{run['id']}")

    def running(self, run):
        current = wait_until(lambda: (r if (r := self.run(run))["status"] == "running" and r.get("pid") else None))
        self.run_processes.append((current["pid"], current["process_created"]))
        return current

    def terminal(self, run, timeout=20):
        return wait_until(lambda: (r if (r := self.run(run))["status"] in ("completed", "failed", "cancelled", "interrupted") else None), timeout)

    def output(self, run):
        return self.directory / "data" / "projects" / run["project_id"] / run["output_path"]

    def cleanup(self):
        # Keep failed-test processes owned by this isolated database recoverable
        # during the test, then close them even if the checkpoint was never seen.
        recorded = list(self.run_processes)
        database = self.directory / 'integration.db'
        if database.exists() and self.env['FOREST_DATABASE_URL'].startswith('sqlite:'):
            import sqlite3
            with sqlite3.connect(database) as session:
                try: recorded.extend(session.execute('SELECT pid, process_created FROM task_runs WHERE pid IS NOT NULL AND process_created IS NOT NULL').fetchall())
                except sqlite3.OperationalError: pass
        elif self.api and self.api.poll() is None and not self.client.is_closed:
            try:
                for project in self.request('GET', '/api/projects?limit=200'):
                    recorded.extend((run['pid'], run['process_created']) for run in self.request('GET', '/api/projects/'+project['id']+'/runs')
                                    if run.get('pid') and run.get('process_created'))
            except (httpx.HTTPError, AssertionError): pass
        for pid, created in set(recorded):
            try:
                process = psutil.Process(pid)
                if abs(process.create_time() - created) < 0.2:
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
            except (psutil.NoSuchProcess, ProcessLookupError):
                pass
        for process in reversed(self.processes):
            if process.poll() is None:
                try:
                    self.stop(process)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        self.client.close()
        for handle in self.log_handles:
            handle.close()


@pytest.fixture(scope="module")
def actual_worker(tmp_path_factory):
    harness = Harness(tmp_path_factory.mktemp("actual-worker"))
    try:
        harness.start_api()
        harness.start_worker()
        yield harness
    finally:
        harness.cleanup()


def test_worker_claim_locks_project_before_task_run(monkeypatch):
    from services.worker import main
    from sqlalchemy.dialects import postgresql
    events = []
    project = object()
    run = SimpleNamespace(status="queued")

    class Session:
        def scalar(self, statement):
            events.append("run")
            assert "FOR UPDATE SKIP LOCKED" in str(statement.compile(dialect=postgresql.dialect()))
            return run

    def lock_project(session, project_id):
        events.append(("project", project_id))
        return project

    monkeypatch.setattr(main, "_lock_project", lock_project)
    claimed, locked_project = main._claim_queued_candidate(
        Session(), SimpleNamespace(id="run-id", project_id="project-id")
    )
    assert claimed is run
    assert locked_project is project
    assert events == [("project", "project-id"), "run"]


def test_retention_preserves_inputs_of_queued_runs(tmp_path):
    import sqlite3

    h = Harness(tmp_path)
    try:
        h.start_api()
        project = h.request("POST", "/api/projects", json={
            "name": "Queued input retention",
            "goal": "Preserve the exact queued input across storage cleanup",
            "budget": {"max_runs": 6, "seconds": 120, "allow_paid": False},
        })
        graph_path = f"/api/projects/{project['id']}/graph"

        def add_command(title, source, inputs=None):
            graph = h.request("GET", graph_path)
            node_id = str(uuid.uuid4())
            result = h.request("POST", graph_path + "/commands", json={
                "request_id": str(uuid.uuid4()),
                "expected_revision": graph["revision"],
                "operation": "add_node",
                "params": {
                    "id": node_id, "branch_id": graph["branches"][0]["id"],
                    "type": "experiment", "title": title, "inputs": inputs or [],
                    "config": {"kind": "command", "command": [sys.executable, "-c", source]},
                },
            })
            return next(node for node in result["graph"]["nodes"] if node["id"] == node_id)

        producer = add_command("Producer", "from pathlib import Path; Path('sample.csv').write_text('7')")
        unused = add_command("Unrelated producer", "print('unreferenced')")
        h.start_worker()
        produced = h.terminal(h.launch(producer))
        unreferenced = h.terminal(h.launch(unused))
        assert produced["status"] == unreferenced["status"] == "completed"
        h.stop(h.worker)
        with sqlite3.connect(tmp_path / "integration.db") as db:
            db.executemany("UPDATE task_runs SET finished_at = '2000-01-01T00:00:00+00:00' WHERE id = ?",
                           [(produced["id"],), (unreferenced["id"],)])

        consumer = add_command("Consumer", "from pathlib import Path; Path('checked.txt').write_text("
                               "Path('sample.csv').read_text())",
                               [{"node_id": producer["id"], "path": "sample.csv"}])
        queued = h.launch(consumer)
        assert queued["status"] == "queued" and queued["dependencies"] == [produced["id"]]

        cleanup = {"project_id": project["id"], "days": 30}
        assert h.request("POST", "/api/settings/cleanup", json=cleanup) == {"deleted_runs": 1}
        assert not h.output(unreferenced).exists()
        assert h.run(produced)["status"] == "completed"
        assert (h.output(produced) / "workspace" / "sample.csv").read_text() == "7"

        h.start_worker()
        completed = h.terminal(queued)
        assert completed["status"] == "completed", completed
        assert (h.output(completed) / "workspace" / "checked.txt").read_text() == "7"

        assert h.request("POST", "/api/settings/cleanup", json=cleanup) == {"deleted_runs": 1}
        assert not h.output(produced).exists()
    finally:
        h.cleanup()


def test_replacing_current_producer_invalidates_bound_results(actual_worker):
    h = actual_worker
    project = h.request("POST", "/api/projects", json={
        "name": "Replace producer results",
        "goal": "Preserve actual dependency lineage when a producer reruns",
        "budget": {"max_runs": 15, "seconds": 120, "allow_paid": False},
    })
    graph_path = f"/api/projects/{project['id']}/graph"

    def add(title, source, inputs=None):
        graph = h.request("GET", graph_path)
        identifier = str(uuid.uuid4())
        result = h.request("POST", graph_path + "/commands", json={
            "request_id": str(uuid.uuid4()), "expected_revision": graph["revision"],
            "operation": "add_node", "params": {
                "id": identifier, "branch_id": graph["branches"][0]["id"],
                "type": "analysis", "title": title, "inputs": inputs or [],
                "config": {"kind": "command", "command": [sys.executable, "-c", source]},
            },
        })
        return next(node for node in result["graph"]["nodes"] if node["id"] == identifier)

    def completed(node, config=None):
        run = h.request("POST", f"/api/nodes/{node['id']}/run", json={
            "request_id": str(uuid.uuid4()), "scope": "single", "config": config or {},
        })
        result = h.terminal(run)
        assert result["status"] == "completed", result
        return result

    def node_state(node):
        return h.request("GET", f"/api/nodes/{node['id']}")

    def producer_script(score):
        return ("from pathlib import Path; "
                f"Path('score.txt').write_text('{score}')")

    pass_score = ("from pathlib import Path; "
                  "Path('score.txt').write_text(Path('input.txt').read_text())")
    producer = add("Producer", producer_script(1))
    consumer = add("Consumer", pass_score, [
        {"node_id": producer["id"], "path": "score.txt", "destination": "input.txt"},
    ])
    downstream = add("Downstream", pass_score, [
        {"node_id": consumer["id"], "path": "score.txt", "destination": "input.txt"},
    ])
    unrelated = add("Unrelated", producer_script(3))

    first = completed(producer)
    # This step refers to the historical run explicitly, not the producer's
    # current node output. Its own completed result must not be invalidated.
    pinned_source = str(h.output(first) / "workspace" / "score.txt")
    pinned = add("Explicit historical run",
                 "from pathlib import Path; Path('score.txt').write_text("
                 f"Path({pinned_source!r}).read_text())",
                 [{"kind": "run", "id": first["id"]}])
    pinned_run = completed(pinned)
    assert pinned_run["dependencies"] == []
    assert (h.output(pinned_run) / "workspace" / "score.txt").read_text() == "1"
    consumer_first = completed(consumer)
    downstream_first = completed(downstream)
    unrelated_run = completed(unrelated)
    assert consumer_first["dependencies"] == [first["id"]]
    assert downstream_first["dependencies"] == [consumer_first["id"]]
    assert (h.output(consumer_first) / "workspace" / "score.txt").read_text() == "1"
    assert (h.output(downstream_first) / "workspace" / "score.txt").read_text() == "1"
    assert all(node_state(node)["results_current"] for node in (producer, consumer, downstream, unrelated, pinned))

    replacement = completed(producer, {"command": [sys.executable, "-c", producer_script(99)]})
    assert replacement["node_revision"] == first["node_revision"]
    assert node_state(producer)["last_run_id"] == replacement["id"]
    assert node_state(producer)["results_current"] is True
    assert (h.output(replacement) / "workspace" / "score.txt").read_text() == "99"
    for node, historical in ((consumer, consumer_first), (downstream, downstream_first)):
        state = node_state(node)
        assert state["last_run_id"] == historical["id"]
        assert state["results_current"] is False
        assert state["needs_rerun"] is True
        assert state["deliverable_status"] == "needs_update"
        assert h.run(historical)["dependencies"] == historical["dependencies"]
        assert (h.output(historical) / "workspace" / "score.txt").read_text() == "1"
    assert node_state(unrelated)["results_current"] is True
    assert node_state(unrelated)["last_run_id"] == unrelated_run["id"]
    assert node_state(pinned)["results_current"] is True
    assert node_state(pinned)["last_run_id"] == pinned_run["id"]
    assert (h.output(pinned_run) / "workspace" / "score.txt").read_text() == "1"

    consumer_second = completed(consumer)
    downstream_second = completed(downstream)
    assert consumer_second["dependencies"] == [replacement["id"]]
    assert downstream_second["dependencies"] == [consumer_second["id"]]
    assert (h.output(consumer_second) / "workspace" / "score.txt").read_text() == "99"
    assert (h.output(downstream_second) / "workspace" / "score.txt").read_text() == "99"
    assert all(node_state(node)["results_current"] for node in (producer, consumer, downstream, unrelated, pinned))

    # A queued graph rerun already owns the new dependency IDs. Replacing a
    # result must not invalidate the correctly scheduled downstream runs.
    batch = h.request("POST", f"/api/nodes/{producer['id']}/run", json={
        "request_id": str(uuid.uuid4()), "scope": "descendants",
    })["runs"]
    runs = {run["node_id"]: run for run in batch}
    assert runs[consumer["id"]]["dependencies"] == [runs[producer["id"]]["id"]]
    assert runs[downstream["id"]]["dependencies"] == [runs[consumer["id"]]["id"]]
    assert h.terminal(runs[downstream["id"]])["status"] == "completed"
    assert (h.output(runs[downstream["id"]]) / "workspace" / "score.txt").read_text() == "1"
    assert all(node_state(node)["results_current"] for node in (producer, consumer, downstream, unrelated, pinned))


@pytest.mark.parametrize("explicit_edge", [False, True])
def test_insert_before_runs_file_producer_first(actual_worker, explicit_edge):
    h = actual_worker
    project, producer = h.project_node(seconds=0.5)
    graph_path = f"/api/projects/{project['id']}/graph"

    def graph_command(operation, params, targets=()):
        graph = h.request("GET", graph_path)
        return h.request("POST", graph_path + "/commands", json={
            "request_id": str(uuid.uuid4()), "expected_revision": graph["revision"],
            "operation": operation, "targets": list(targets), "params": params,
        })

    consumer_id, checkpoint_id = str(uuid.uuid4()), str(uuid.uuid4())
    binding = {"node_id": producer["id"], "path": "metrics.json", "destination": "input.json"}
    graph_command("add_node", {
        "id": consumer_id, "type": "analysis", "title": "Consume metrics", "inputs": [binding],
        "config": {"kind": "command", "command": [
            sys.executable, "-c",
            "from pathlib import Path; Path('copied.json').write_bytes(Path('input.json').read_bytes())",
        ]},
    })
    if explicit_edge:
        graph_command("add_dependency", {"source": producer["id"], "target": consumer_id})
    inserted = graph_command("insert_before", {"node": {
        "id": checkpoint_id, "type": "experiment", "title": "Checkpoint",
        "config": {"kind": "command", "command": [sys.executable, "-c", "print('checkpoint')"]},
    }}, [consumer_id])
    consumer = next(node for node in inserted["graph"]["nodes"] if node["id"] == consumer_id)
    assert consumer["inputs"] == [binding]

    result = h.request("POST", f"/api/nodes/{checkpoint_id}/run", json={
        "request_id": str(uuid.uuid4()), "scope": "to_here",
    })
    scheduled = result.get("runs", [result])
    assert [run["node_id"] for run in scheduled] == [producer["id"], checkpoint_id]
    producer_run, checkpoint_run = scheduled
    assert checkpoint_run["dependencies"] == [producer_run["id"]]
    assert h.terminal(checkpoint_run)["status"] == "completed"
    assert h.run(producer_run)["status"] == "completed"

    consumer_run = h.terminal(h.launch(consumer))
    assert consumer_run["status"] == "completed"
    produced = h.output(producer_run) / "workspace" / "metrics.json"
    consumed = h.output(consumer_run) / "workspace" / "copied.json"
    assert consumed.read_bytes() == produced.read_bytes()


@pytest.mark.parametrize("explicit_edge", [False, True])
def test_split_rebinds_file_consumers_to_final_step(actual_worker, explicit_edge):
    h = actual_worker
    project = h.request("POST", "/api/projects", json={
        "name": "Split output rebinding",
        "goal": "Keep file inputs connected after splitting a producer",
        "budget": {"max_runs": 8, "seconds": 120, "allow_paid": False},
    })
    graph_path = f"/api/projects/{project['id']}/graph"

    def graph_command(operation, params, targets=()):
        graph = h.request("GET", graph_path)
        return h.request("POST", graph_path + "/commands", json={
            "request_id": str(uuid.uuid4()), "expected_revision": graph["revision"],
            "operation": operation, "targets": list(targets), "params": params,
        })

    def step(title, source, **fields):
        return {"id": str(uuid.uuid4()), "type": "experiment", "title": title,
                "config": {"kind": "command", "command": [sys.executable, "-c", source]},
                **fields}

    def run(node):
        result = h.terminal(h.launch(node))
        assert result["status"] == "completed", result
        return h.output(result) / "workspace"

    producer = step("Producer", "from pathlib import Path; Path('sample.csv').write_text('7')")
    binding = {"node_id": producer["id"], "path": "sample.csv", "destination": "input.csv"}
    consumer = step("Consumer", "from pathlib import Path; Path('checked.txt').write_text("
                    "Path('input.csv').read_text())", inputs=[binding])
    graph_command("add_node", producer)
    graph_command("add_node", consumer)
    if explicit_edge:
        graph_command("add_dependency", {"source": producer["id"], "target": consumer["id"]})
    original_output = run(producer)
    assert (run(consumer) / "checked.txt").read_text() == "7"

    first = step("First step", "print('preparation')")
    final = step("Final step", "from pathlib import Path; Path('sample.csv').write_text('99')")
    split = graph_command("split_node", {"parts": [first, final]}, [producer["id"]])
    nodes = {node["id"]: node for node in split["graph"]["nodes"]}
    rebound = nodes[consumer["id"]]["inputs"][0]
    assert rebound == {**binding, "node_id": final["id"], "previous_node_id": producer["id"],
                       "needs_rebinding": True}
    assert nodes[producer["id"]]["archived"]
    assert (original_output / "sample.csv").read_text() == "7"
    assert sum(edge["source"] == final["id"] and edge["target"] == consumer["id"]
               for edge in split["graph"]["edges"]) == int(explicit_edge)

    run(first)
    run(final)
    graph_command("edit_node", {"inputs": [{**binding, "node_id": final["id"]}]}, [consumer["id"]])
    assert (run(consumer) / "checked.txt").read_text() == "99"


@pytest.mark.parametrize("explicit_edge", [False, True])
@pytest.mark.parametrize("mapped", [False, True, "confirm_later"])
def test_reparent_handles_file_only_parent(actual_worker, explicit_edge, mapped):
    h = actual_worker
    project = h.request("POST", "/api/projects", json={
        "name": "File-only reparent",
        "goal": "Use the new parent's output, or require a binding review",
        "budget": {"max_runs": 6, "seconds": 120, "allow_paid": False},
    })
    graph_path = f"/api/projects/{project['id']}/graph"

    def command(operation, params, targets=()):
        graph = h.request("GET", graph_path)
        return h.request("POST", graph_path + "/commands", json={
            "request_id": str(uuid.uuid4()), "expected_revision": graph["revision"],
            "operation": operation, "targets": list(targets), "params": params,
        })

    def add_step(title, source, **fields):
        node = {"id": str(uuid.uuid4()), "type": "experiment", "title": title,
                "config": {"kind": "command", "command": [sys.executable, "-c", source]},
                **fields}
        command("add_node", node)
        return node

    def run(node):
        result = h.terminal(h.launch(node))
        assert result["status"] == "completed", result
        return h.output(result) / "workspace"

    def producer(value):
        return add_step(f"Producer {value}",
                        f"from pathlib import Path; Path('sample.csv').write_text({value!r})")

    old, new = producer("7"), producer("99")
    binding = {"node_id": old["id"], "path": "sample.csv", "destination": "input.csv"}
    consumer = add_step("Consumer", "from pathlib import Path; Path('checked.txt').write_text("
                        "Path('input.csv').read_text())", inputs=[binding])
    if explicit_edge:
        command("add_dependency", {"source": old["id"], "target": consumer["id"]})
    run(old)
    run(new)
    assert (run(consumer) / "checked.txt").read_text() == "7"

    params = {"parent_id": new["id"]}
    if mapped == "confirm_later":
        command("reparent_subtree", params, [consumer["id"]])
    if mapped:
        params["input_map"] = {old["id"]: new["id"]}
    result = command("reparent_subtree", params, [consumer["id"]])
    rebound = next(node["inputs"][0] for node in result["graph"]["nodes"]
                   if node["id"] == consumer["id"])
    if mapped:
        assert (run(consumer) / "checked.txt").read_text() == "99"
        assert rebound == {**binding, "node_id": new["id"]}
    else:
        launch = h.client.post(f"/api/nodes/{consumer['id']}/run",
                               json={"request_id": str(uuid.uuid4()), "scope": "single"})
        assert launch.status_code == 409, launch.text
        assert "INPUT_UNAVAILABLE" in launch.text
        assert rebound == {**binding, "needs_rebinding": True}
        assert result["impact"]["input_bindings_required"][0]["node_id"] == consumer["id"]


def test_real_process_survives_client_close_and_api_restart(actual_worker):
    h = actual_worker
    _, node = h.project_node(seconds=3)
    run = h.launch(node)
    h.running(run)
    h.client.close()
    h.stop(h.api)
    time.sleep(1)
    h.client = httpx.Client(base_url=h.base_url, timeout=12)
    h.start_api()
    completed = h.terminal(run)
    assert completed["status"] == "completed", completed
    assert completed["metrics"]["ticks"] > 10
    assert (h.output(run) / "heartbeat.txt").is_file()
    assert (h.output(run) / "result.json").is_file()


@pytest.mark.parametrize("policy, override", [("reference", False), ("reference", True), ("copy", False)])
def test_forked_run_receives_reference_policy_data(actual_worker, policy, override):
    h = actual_worker
    project = h.request("POST", "/api/projects", json={
        "name": "Forked data reference " + str(uuid.uuid4())[:8],
        "goal": "Run a forked task with referenced branch data.",
        "budget": {"max_runs": 5, "seconds": 60, "allow_paid": False},
    })
    source_branch = h.request("GET", f"/api/projects/{project['id']}/graph")["branches"][0]
    source_path = str(Path(source_branch["workspace"]) / "data" / "train.txt")
    h.request("PUT", f"/api/projects/{project['id']}/file", json={
        "path": source_path,
        "content": "1",
        "expected_revision": 0,
    })
    file_listing = h.request("GET", f"/api/projects/{project['id']}/files")
    assert any(file["path"] == source_path for file in file_listing["files"]), file_listing
    graph = h.request("GET", f"/api/projects/{project['id']}/graph")
    node_id = str(uuid.uuid4())
    command = [
        sys.executable,
        "-c",
        (
            "import json; from pathlib import Path; value=Path('data/train.txt').read_text(); "
            "Path('metrics.json').write_text(json.dumps({'score': int(value)}))"
        ),
    ]
    created = h.request("POST", f"/api/projects/{project['id']}/graph/commands", json={
        "request_id": str(uuid.uuid4()),
        "expected_revision": graph["revision"],
        "operation": "add_node",
        "targets": [],
        "params": {
            "id": node_id,
            "branch_id": graph["branches"][0]["id"],
            "type": "experiment",
            "title": "Read referenced training data",
            "config": {"kind": "command", "command": command, "timeout": 15},
        },
    })
    graph = created["graph"]
    forked = h.request("POST", f"/api/projects/{project['id']}/graph/commands", json={
        "request_id": str(uuid.uuid4()),
        "expected_revision": graph["revision"],
        "operation": "fork_branch",
        "targets": [node_id],
        "params": {
            "name": "Data reference candidate",
            "copy_policy": {"code": True, "data": policy, "results": False},
        },
    })
    forked_node = next(node for node in forked["graph"]["nodes"] if node.get("forked_from") == node_id)
    forked_branch = next(branch for branch in forked["graph"]["branches"] if branch["id"] == forked_node["branch_id"])
    destination = Path(forked_branch["workspace"]) / "data" / "train.txt"
    if policy == "reference":
        assert forked_branch["input_mapping"]
        assert not (Path(h.env["FOREST_DATA_DIR"]) / "projects" / project["id"] / destination).exists()

    def current_node():
        graph = h.request("GET", f"/api/projects/{project['id']}/graph")
        return next(node for node in graph["nodes"] if node["id"] == forked_node["id"])

    def score(run):
        return json.loads((h.output(run) / "workspace" / "metrics.json").read_text())["score"]

    run = h.terminal(h.launch(forked_node), timeout=30)
    assert run["status"] == "completed", run
    assert score(run) == 1
    if override:
        h.request("PUT", f"/api/projects/{project['id']}/file", json={
            "path": str(destination), "content": "7", "expected_revision": 0,
        })
        local = h.terminal(h.launch(forked_node), timeout=30)
        assert local["status"] == "completed", local
        assert score(local) == 7
    assert current_node()["results_current"] is True

    h.request("PUT", f"/api/projects/{project['id']}/file", json={
        "path": source_path, "content": "99", "expected_revision": 1,
    })
    node = current_node()
    if override or policy == "copy":
        assert node["results_current"] is True
        assert not node.get("needs_rerun")
        return

    assert node["results_current"] is False
    assert node["needs_rerun"] is True
    assert node["deliverable_status"] == "needs_update"
    rerun = h.terminal(h.launch(node), timeout=30)
    assert rerun["status"] == "completed", rerun
    assert score(rerun) == 99
    assert current_node()["results_current"] is True
    assert score(h.run(run)) == 1


@pytest.mark.parametrize('kind', ['command', 'experiment'])
@pytest.mark.parametrize('artifact,payload,invalid', [
    ('metrics.json', '{"score":1,"score":99}', True),
    ('metrics.json', '{"score":1,"sc\\u006fre":1}', True),
    ('measurements.json', '{"score":42,"nested":[{"a":1,"a":2}]}', True),
    ('measurements.json', '{"score":42,"nested":[{"a":1},{"a":2}]}', False),
])
def test_command_metrics_reject_duplicate_keys_before_current_result_promotion(
        actual_worker, kind, artifact, payload, invalid):
    h = actual_worker
    _, node = h.project_node(seconds=.1)
    script = f"from pathlib import Path; Path({artifact!r}).write_text({payload!r})"
    h.request('PATCH', f"/api/nodes/{node['id']}", json={
        'config': {'kind': kind, 'command': [sys.executable, '-c', script],
                   'metrics_file': artifact}})
    current = h.request('GET', f"/api/nodes/{node['id']}")
    run = h.launch(current)
    completed = h.terminal(run)
    actual_file = h.output(run) / 'workspace' / artifact
    receipt = json.loads((h.output(run) / 'execution.json').read_text())
    assert receipt['status'] == 'completed' and receipt['exit_code'] == 0
    assert actual_file.read_text() == payload
    after = h.request('GET', f"/api/nodes/{node['id']}")
    assert after['latest_run_id'] == run['id']
    if invalid:
        assert completed['status'] == 'failed', completed
        assert 'Duplicate JSON key' in completed['error']
        assert 'score' not in (completed.get('metrics') or {})
        assert after['results_current'] is False
    else:
        assert completed['status'] == 'completed', completed
        assert completed['metrics']['score'] == 42
        assert completed['metrics']['nested'] == [{'a': 1}, {'a': 2}]
        assert after['results_current'] is True


def test_reevaluation_requires_completed_training_source(actual_worker, monkeypatch):
    import numpy as np
    import pandas as pd
    from research.experiments import case

    h = actual_worker
    project, node = h.project_node()
    root = Path(h.env["FOREST_DATA_DIR"]) / "projects" / project["id"]
    source = root / "calibration-source"
    rows = np.arange(240)
    frame = pd.DataFrame({"feature": rows / len(rows), "target": rows % 2})
    monkeypatch.setattr(case, "_download_dataset", lambda *_: (frame, len(frame)))
    case.prepare(source, {
        "datasets": ["adult"], "seeds": [7], "c_grid": [0.1], "hgb_iterations": 3,
        "bootstrap_samples": 100, "calibration_budgets": [], "n_threads": 1,
    })
    case.train(source)

    def fail_fit(*_args, **_kwargs):
        raise RuntimeError("Injected newer fit failure")

    with monkeypatch.context() as failing:
        failing.setattr(case.LogisticRegression, "fit", fail_fit)
        with pytest.raises(RuntimeError, match="Injected newer fit failure"):
            case.train(source, {"c_grid": [10.0]})

    h.request("PATCH", f"/api/nodes/{node['id']}", json={"config": {
        "kind": "experiment", "command": None, "example": "class_weight_calibration", "stage": "evaluate",
        "source_path": source.name, "timeout": 30,
    }})
    node = h.request("GET", f"/api/nodes/{node['id']}")
    failed = h.terminal(h.launch(node), timeout=40)
    assert failed["status"] == "failed", failed
    assert "training attempt did not complete" in json.dumps(failed)
    assert not (h.output(failed) / "predictions.csv").exists()

    case.train(source)
    completed = h.terminal(h.launch(node), timeout=40)
    assert completed["status"] == "completed", completed
    assert json.loads((h.output(completed) / "metrics.json").read_text())["status"] == "ANALYZED"
    receipt = "training_attempt.json"
    assert (h.output(completed) / receipt).read_bytes() == (source / receipt).read_bytes()


def test_paper_picker_and_api_require_numeric_metrics_from_real_runs(actual_worker):
    h = actual_worker
    project = h.request("POST", "/api/projects", json={
        "name": "Paper evidence eligibility " + str(uuid.uuid4())[:8],
        "goal": "Use completed local computation as manuscript evidence",
        "budget": {"max_runs": 5, "seconds": 120, "allow_paid": False},
    })

    def add_command(title, source):
        graph = h.request("GET", f"/api/projects/{project['id']}/graph")
        node_id = str(uuid.uuid4())
        result = h.request("POST", f"/api/projects/{project['id']}/graph/commands", json={
            "request_id": str(uuid.uuid4()),
            "expected_revision": graph["revision"],
            "operation": "add_node",
            "targets": [],
            "params": {
                "id": node_id,
                "branch_id": graph["branches"][0]["id"],
                "type": "experiment",
                "title": title,
                "config": {"kind": "command", "command": [sys.executable, "-c", source], "timeout": 20},
            },
        })
        node = next(item for item in result["graph"]["nodes"] if item["id"] == node_id)
        return h.terminal(h.launch(node), timeout=30)

    missing_metrics = add_command("Completed command without measurements", "print('completed without metrics')")
    assert missing_metrics["status"] == "completed"
    assert not (h.output(missing_metrics) / "metrics.json").exists()
    runs = h.request("GET", f"/api/projects/{project['id']}/runs?include_manuscript_evidence=true")
    missing_entry = next(run for run in runs if run["id"] == missing_metrics["id"])
    assert missing_entry["manuscript_evidence"]["ready"] is False

    rejected = h.client.post(f"/api/papers/{project['id']}/generate", json={
        "request_id": str(uuid.uuid4()),
        "run_ids": [missing_metrics["id"]],
        "figure_ids": [],
        "manuscript_type": "full_paper",
    })
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["detail"]["code"] == "INVALID_EVIDENCE"
    assert "metrics file" in rejected.json()["detail"]["message"]
    current_runs = h.request("GET", f"/api/projects/{project['id']}/runs")
    assert all(run["kind"] != "paper_generate" for run in current_runs)

    measured = add_command(
        "Completed arithmetic command with measured output",
        "import json; from pathlib import Path; total=sum(range(100)); Path('metrics.json').write_text(json.dumps({'sum': total})); print(total)",
    )
    assert measured["status"] == "completed"
    metrics = h.output(measured) / "workspace" / "metrics.json"
    assert json.loads(metrics.read_text())["sum"] == sum(range(100))
    runs = h.request("GET", f"/api/projects/{project['id']}/runs?include_manuscript_evidence=true")
    measured_entry = next(run for run in runs if run["id"] == measured["id"])
    assert measured_entry["manuscript_evidence"] == {
        "ready": True,
        "metrics_file": "workspace/metrics.json",
        "numeric_measurements": 1,
    }

    oversized = add_command(
        "Completed command with an oversized integer metric",
        "from pathlib import Path; Path('metrics.json').write_text('{\"measurement\":' + '9' * 400 + '}')",
    )
    assert oversized["status"] == "completed"
    runs = h.request("GET", f"/api/projects/{project['id']}/runs?include_manuscript_evidence=true")
    oversized_entry = next(run for run in runs if run["id"] == oversized["id"])
    assert oversized_entry["manuscript_evidence"]["ready"] is False
    assert "supported numeric range" in oversized_entry["manuscript_evidence"]["reason"]

    oversized_rejected = h.client.post(f"/api/papers/{project['id']}/generate", json={
        "request_id": str(uuid.uuid4()),
        "run_ids": [oversized["id"]],
        "figure_ids": [],
        "manuscript_type": "full_paper",
    })
    assert oversized_rejected.status_code == 422, oversized_rejected.text
    assert oversized_rejected.json()["detail"]["code"] == "INVALID_EVIDENCE"


def test_pause_resume_stops_and_restarts_actual_process_group(actual_worker):
    h = actual_worker
    _, node = h.project_node(seconds=4, child=True)
    run = h.launch(node)
    h.running(run)
    heartbeat = h.output(run) / "heartbeat.txt"
    child_heartbeat = h.output(run) / "child_heartbeat.txt"
    wait_until(lambda: child_heartbeat.exists() and heartbeat.exists())
    paused = h.control_request(f"/api/runs/{run['id']}/pause", json={})
    assert paused["status"] == "paused"
    time.sleep(0.2)
    before = (heartbeat.read_text(), child_heartbeat.read_text())
    time.sleep(0.5)
    assert (heartbeat.read_text(), child_heartbeat.read_text()) == before
    h.control_request(f"/api/runs/{run['id']}/resume", json={})
    wait_until(lambda: heartbeat.read_text() != before[0])
    assert h.terminal(run)["status"] == "completed"


def test_live_container_executor_uses_recalculated_timeout_after_resume(tmp_path):
    h = Harness(tmp_path)
    binary_dir, state_dir = install_fake_docker(tmp_path)
    h.env = {**h.env, "PATH": str(binary_dir) + os.pathsep + h.env["PATH"],
             "FOREST_FAKE_DOCKER_STATE": str(state_dir)}
    try:
        h.start_api()
        h.start_worker()
        project, node = h.project_node(seconds=4, timeout=30)
        project = h.request("GET", f"/api/projects/{project['id']}")
        initial_budget = {**project["budget"], "seconds": 2}
        h.request("PATCH", f"/api/projects/{project['id']}",
                  json={"expected_revision": project["revision"], "budget": initial_budget})
        script = "import pathlib,time; p=pathlib.Path('starts.txt'); p.write_text(str(int(p.read_text())+1) if p.exists() else '1'); time.sleep(3); pathlib.Path('finished.txt').write_text('ok')"
        h.request("PATCH", f"/api/nodes/{node['id']}", json={"config": {
            "kind": "command", "command": [sys.executable, "-c", script],
            "execution_backend": "container", "container": {"memory": "256m"}, "timeout": 30}})
        run = h.launch(node)
        active = h.running(run)
        output = h.output(run)
        handle_path = output / "container_task.json"
        job = wait_until(lambda: json.loads(handle_path.read_text()) if handle_path.exists() else None)
        wait_until(lambda: (output / "workspace" / "starts.txt").exists())
        assert active["config"]["timeout"] == 2

        paused = h.control_request(f"/api/runs/{run['id']}/pause", json={})
        assert paused["status"] == "paused"
        current_project = h.request("GET", f"/api/projects/{project['id']}")
        increased_budget = {**current_project["budget"], "seconds": 20}
        h.request("PATCH", f"/api/projects/{project['id']}",
                  json={"expected_revision": current_project["revision"], "budget": increased_budget})
        resumed = h.control_request(f"/api/runs/{run['id']}/resume", json={})
        assert resumed["status"] == "running"
        assert resumed["pid"] == active["pid"]
        assert resumed["config"]["timeout"] == 20

        completed = h.terminal(run, timeout=15)
        assert completed["status"] == "completed", completed
        assert (output / "workspace" / "finished.txt").read_text() == "ok"
        assert (output / "workspace" / "starts.txt").read_text() == "1"
        assert json.loads(handle_path.read_text())["container_id"] == job["container_id"]
    finally:
        h.cleanup()


def test_failed_log_read_stops_the_live_container_before_the_run_ends(tmp_path):
    h = Harness(tmp_path)
    binary_dir, state_dir = install_fake_docker(tmp_path)
    h.env = {**h.env, "PATH": str(binary_dir) + os.pathsep + h.env["PATH"],
             "FOREST_FAKE_DOCKER_STATE": str(state_dir)}
    failing = state_dir / "failing-actions"
    task = None

    def task_running():
        return psutil.pid_exists(task) and psutil.Process(task).status() != psutil.STATUS_ZOMBIE

    try:
        h.start_api()
        h.start_worker()
        _, node = h.project_node(seconds=4, timeout=60)
        script = "import os,pathlib,time; pathlib.Path('task.pid').write_text(str(os.getpid())); time.sleep(60)"
        h.request("PATCH", f"/api/nodes/{node['id']}", json={"config": {
            "kind": "command", "command": [sys.executable, "-c", script],
            "execution_backend": "container", "container": {"memory": "256m"}, "timeout": 60}})
        run = h.launch(node)
        h.running(run)
        output = h.output(run)
        pid_file = output / "workspace" / "task.pid"
        task = int(wait_until(lambda: pid_file.read_text().strip() if pid_file.exists() else ""))

        # The executor fails on a log read while Docker also refuses to stop the task.
        failing.write_text("logs stop")
        result_path = output / "container_result.json"
        receipt = wait_until(lambda: json.loads(result_path.read_text()) if result_path.exists() else None)
        assert (receipt["status"], receipt["stop_confirmed"]) == ("unknown", False)
        unconfirmed = wait_until(lambda: next(
            (r for r in [h.run(run)] if r["resource"].get("container_stop_confirmed") is False), None))
        assert unconfirmed["status"] == "running"
        assert "could not be confirmed stopped" in unconfirmed["error"]
        assert json.loads((output / "result.json").read_text())["status"] == "failed"
        assert task_running()

        # The run ends once a later attempt confirms that the container stopped.
        failing.write_text("logs")
        ended = h.terminal(run, timeout=15)
        assert ended["status"] == "failed", ended
        assert "Container log read failed" in ended["error"]
        assert ended["resource"]["container_stop_confirmed"] is True
        receipt = json.loads(result_path.read_text())
        assert (receipt["status"], receipt["stop_confirmed"]) == ("failed", True)
        wait_until(lambda: not task_running())
        assert h.worker.poll() is None
    finally:
        if task and psutil.pid_exists(task):
            os.kill(task, signal.SIGKILL)
        h.cleanup()


def test_cancel_terminates_executor_and_descendant(actual_worker):
    h = actual_worker
    _, node = h.project_node(seconds=25, child=True)
    run = h.launch(node)
    active = h.running(run)
    child_file = h.output(run) / "child.pid"
    # File creation and PID write are separate observable events.
    child_pid = int(wait_until(lambda: child_file.read_text().strip() if child_file.exists() else ''))
    cancelled = h.control_request(f"/api/runs/{run['id']}/cancel", json={})
    assert cancelled["status"] == "cancelled"
    def stopped(pid):
        return not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    wait_until(lambda: stopped(active["pid"]) and stopped(child_pid))
    assert h.run(run)["status"] == "cancelled"
    # The executor is a direct child of the live worker. Cancellation must not
    # leave it as a zombie after the worker has stopped the command process.
    wait_until(lambda: not psutil.pid_exists(active["pid"]), timeout=5)
    assert h.worker.poll() is None


def test_cancel_records_consumed_time_before_releasing_project_reservation(actual_worker):
    h = actual_worker
    _, node = h.project_node(seconds=25, timeout=25,
                            budget={"max_runs": 20, "seconds": 8, "allow_paid": False})
    first = h.launch(node)
    h.running(first)
    time.sleep(0.25)
    cancelled = h.control_request(f"/api/runs/{first['id']}/cancel", json={})
    assert cancelled["status"] == "cancelled"
    consumed = cancelled["resource"]["elapsed_seconds"]
    assert consumed >= 0.2

    second = h.launch(node)
    assert 0 < second["config"]["timeout"] < 8
    assert abs(second["config"]["timeout"] - (8 - consumed)) < 0.4


def test_cancel_while_paused_records_wall_elapsed_before_releasing_reservation(actual_worker):
    h = actual_worker
    _, node = h.project_node(seconds=25, timeout=25,
                            budget={"max_runs": 20, "seconds": 8, "allow_paid": False})
    first = h.launch(node)
    h.running(first)
    time.sleep(0.25)
    paused = h.control_request(f"/api/runs/{first['id']}/pause", json={})
    assert paused["status"] == "paused"
    time.sleep(0.3)
    cancelled = h.control_request(f"/api/runs/{first['id']}/cancel", json={})
    assert cancelled["status"] == "cancelled"
    consumed = cancelled["resource"]["elapsed_seconds"]
    assert consumed >= 0.45

    second = h.launch(node)
    assert 0 < second["config"]["timeout"] < 8
    assert abs(second["config"]["timeout"] - (8 - consumed)) < 0.4


def test_resume_recalculates_against_current_project_time_budget(actual_worker):
    h = actual_worker
    project, node = h.project_node(seconds=25, timeout=25,
                                   budget={"max_runs": 20, "seconds": 8, "allow_paid": False})
    run = h.launch(node)
    h.running(run)
    time.sleep(0.25)
    paused = h.control_request(f"/api/runs/{run['id']}/pause", json={})
    assert paused["status"] == "paused"

    h.request("PATCH", f"/api/projects/{project['id']}", json={
        "budget": {"max_runs": 20, "seconds": 4, "allow_paid": False},
    })
    resumed = h.control_request(f"/api/runs/{run['id']}/resume", json={})
    assert resumed["status"] == "running"
    assert resumed["config"]["timeout"] == 4
    assert resumed["resource"]["time_budget"]["effective_total_timeout_seconds"] == 4
    cancelled = h.control_request(f"/api/runs/{run['id']}/cancel", json={})
    assert cancelled["status"] == "cancelled"


def test_resume_restores_requested_timeout_when_project_time_budget_is_removed(actual_worker):
    h = actual_worker
    project, node = h.project_node(seconds=25, timeout=30,
                                   budget={"max_runs": 20, "seconds": 4, "allow_paid": False})
    run = h.launch(node)
    assert run["config"]["timeout"] == 4
    h.running(run)
    time.sleep(0.25)
    paused = h.control_request(f"/api/runs/{run['id']}/pause", json={})
    assert paused["status"] == "paused"

    h.request("PATCH", f"/api/projects/{project['id']}", json={
        "budget": {"max_runs": 20, "allow_paid": False},
    })
    resumed = h.control_request(f"/api/runs/{run['id']}/resume", json={})
    assert resumed["status"] == "running"
    assert resumed["config"]["timeout"] == 30
    assert resumed["resource"]["time_budget"]["effective_total_timeout_seconds"] == 30
    assert resumed["resource"]["elapsed_seconds"] >= 0.2

    cancelled = h.control_request(f"/api/runs/{run['id']}/cancel", json={})
    assert cancelled["status"] == "cancelled"


def test_resume_rejects_live_paused_run_after_wall_clock_budget_is_spent(actual_worker):
    h = actual_worker
    _, node = h.project_node(seconds=25, timeout=25,
                            budget={"max_runs": 20, "seconds": 1, "allow_paid": False})
    run = h.launch(node)
    h.running(run)
    time.sleep(0.15)
    paused = h.control_request(f"/api/runs/{run['id']}/pause", json={})
    assert paused["status"] == "paused" and paused["pid"] is not None

    # A live paused executor still consumes the wall-clock project budget.
    time.sleep(1.1)
    resumed = h.client.post(f"/api/runs/{run['id']}/resume", json={})
    assert resumed.status_code == 409, resumed.text
    assert resumed.json()["detail"]["code"] == "TIME_BUDGET_EXHAUSTED"
    current = h.run(run)
    assert current["status"] == "paused"
    cancelled = h.control_request(f"/api/runs/{run['id']}/cancel", json={})
    assert cancelled["status"] == "cancelled"


def test_waiting_resume_admission_charges_time_since_worker_checkpoint():
    from services.worker.scheduler import reserve_project_time

    waiting_since = time.time() - 1.25
    run = SimpleNamespace(
        id="waiting-run",
        status="waiting",
        pid=None,
        started_at=None,
        config={"timeout": 10},
        resource={
            "elapsed_seconds": 1.0,
            "elapsed_before_wait": 1.0,
            "waiting_started_at": waiting_since,
            "time_budget": {
                "requested_task_timeout_seconds": 10,
                "effective_total_timeout_seconds": 10,
                "reservation_state": "held",
            },
        },
    )

    class Session:
        def scalars(self, statement):
            return [run]

    project = SimpleNamespace(id="project", budget={"seconds": 2}, revision=4)
    reserved, held_by_other = reserve_project_time(Session(), project, run)
    assert not reserved
    assert held_by_other == 0
    assert run.resource["elapsed_seconds"] >= 2
    assert run.resource["time_budget"]["reservation_state"] == "deferred"


def test_paused_container_elapsed_limits_the_next_run_reservation():
    from datetime import datetime, timedelta, timezone
    from services.worker.scheduler import reserve_project_time

    paused = SimpleNamespace(
        id="paused-container-run",
        status="paused",
        pid=None,
        started_at=(datetime.now(timezone.utc) - timedelta(seconds=1.5)).isoformat(),
        config={"timeout": 0.6},
        resource={
            "elapsed_seconds": 0.2,
            "elapsed_before_attempt": 0.0,
            "paused_live_attempt": True,
            "time_budget": {
                "requested_task_timeout_seconds": 0.6,
                "effective_total_timeout_seconds": 0.6,
                "reservation_state": "held",
            },
        },
    )
    next_run = SimpleNamespace(
        id="next-run",
        status="queued",
        pid=None,
        started_at=None,
        config={"timeout": 10},
        resource={
            "time_budget": {
                "requested_task_timeout_seconds": 10,
                "effective_total_timeout_seconds": 10,
                "reservation_state": "held",
            },
        },
    )

    class Session:
        def scalars(self, statement):
            return [paused, next_run]

    project = SimpleNamespace(id="project", budget={"seconds": 2.5}, revision=4)
    reserved, held_by_other = reserve_project_time(Session(), project, next_run)
    assert reserved
    assert held_by_other == 0
    # The paused container used about 1.5 seconds, leaving about 1 second.
    # A checkpoint-only calculation would incorrectly leave about 1.9 seconds.
    assert 0.8 < next_run.config["timeout"] < 1.1


@pytest.mark.parametrize("pending_marker", [
    "container_reconnect_pending_dispatch",
    "live_process_pending_dispatch",
])
def test_resumed_live_attempt_queue_interval_is_included_before_worker_dispatch(pending_marker):
    from datetime import datetime, timedelta, timezone
    from services.worker.scheduler import reserve_project_time

    resumed = SimpleNamespace(
        id="resumed-container-run",
        status="queued",
        pid=None,
        started_at=(datetime.now(timezone.utc) - timedelta(seconds=1.5)).isoformat(),
        config={"timeout": 10},
        resource={
            "elapsed_seconds": 0.2,
            "elapsed_before_attempt": 0.0,
            pending_marker: True,
            "time_budget": {
                "requested_task_timeout_seconds": 10,
                "effective_total_timeout_seconds": 10,
                "reservation_state": "held",
            },
        },
    )

    class Session:
        def scalars(self, statement):
            return [resumed]

    project = SimpleNamespace(id="project", budget={"seconds": 8}, revision=5)
    reserved, held_by_other = reserve_project_time(Session(), project, resumed)
    assert reserved
    assert held_by_other == 0
    assert resumed.resource["elapsed_seconds"] >= 1.4
    assert resumed.resource[pending_marker] is True


def test_live_child_continues_only_when_worker_dispatches_after_admission(tmp_path, monkeypatch):
    import signal
    from services.worker.main import resume_live_process_for_dispatch

    events = []

    class FakeManager:
        def signal_all(self, signum):
            events.append(signum)

    monkeypatch.setattr("services.worker.main.process_manager", lambda workspace, config: FakeManager())
    resume_live_process_for_dispatch(
        {"execution_backend": "local"}, tmp_path,
        {"live_process_pending_dispatch": True},
    )
    assert events == [signal.SIGCONT]
    events.clear()
    resume_live_process_for_dispatch(
        {"execution_backend": "container"}, tmp_path,
        {"live_process_pending_dispatch": True},
    )
    assert events == []


def test_waiting_snapshot_refresh_does_not_overwrite_concurrent_resume():
    from services.api.db import Project, TaskRun
    from services.worker.main import _lock_waiting_snapshot

    resumed = SimpleNamespace(
        id="waiting-run",
        status="queued",
        resource={
            "live_process_pending_dispatch": True,
            "time_budget": {"effective_total_timeout_seconds": 12, "reservation_state": "held"},
        },
    )
    project = SimpleNamespace(id="project")
    statements = []

    class Session:
        bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        def scalar(self, statement):
            statements.append(statement)
            entity = statement.column_descriptions[0]["entity"]
            return project if entity is Project else resumed

    stale_waiting_snapshot = {
        "id": resumed.id,
        "project_id": project.id,
        "status": "waiting",
        "resource": {"waiting_started_at": 1234.0, "elapsed_before_wait": 4.0},
    }
    original_resource = dict(resumed.resource)

    assert _lock_waiting_snapshot(Session(), stale_waiting_snapshot) is None
    assert resumed.resource == original_resource
    assert len(statements) == 2
    assert all(statement._for_update_arg is not None for statement in statements)
    assert statements[-1]._execution_options["populate_existing"] is True


def test_budget_exhausted_elapsed_freezes_when_awaited_child_stops():
    from datetime import datetime, timezone
    from services.worker.scheduler import _elapsed_seconds_at, freeze_budget_exhausted_elapsed

    exhausted = SimpleNamespace(status="budget_exhausted", resource={
        "elapsed_seconds": 60,
        "elapsed_before_wait": 40,
        "waiting_started_at": 100.0,
        "time_budget": {"effective_total_timeout_seconds": 80},
    })
    frozen_at = datetime.fromtimestamp(150.0, timezone.utc)

    assert freeze_budget_exhausted_elapsed(exhausted, frozen_at) == 90
    assert exhausted.resource["elapsed_seconds"] == 90
    assert "waiting_started_at" not in exhausted.resource
    assert "elapsed_before_wait" not in exhausted.resource
    later = datetime.fromtimestamp(900.0, timezone.utc)
    assert _elapsed_seconds_at(exhausted, later) == 90


def test_budget_exhausted_receipt_does_not_start_an_idle_wait_clock():
    from services.worker.main import _waiting_outcome_resource

    resource = {
        "elapsed_seconds": 75,
        "waiting_started_at": 100.0,
        "elapsed_before_wait": 60,
    }
    exhausted = _waiting_outcome_resource(
        resource, {"status": "budget_exhausted", "wait_for": {"process_id": "p1"}},
        observed_at=200.0,
    )
    assert exhausted["elapsed_seconds"] == 75
    assert "waiting_started_at" not in exhausted
    assert "elapsed_before_wait" not in exhausted

    waiting = _waiting_outcome_resource(
        {"elapsed_seconds": 75}, {"status": "waiting", "wait_for": {"process_id": "p1"}},
        observed_at=200.0,
    )
    assert waiting["waiting_started_at"] == 200
    assert waiting["elapsed_before_wait"] == 75


def test_recovery_pauses_detached_running_container_before_queueing_reconnect(tmp_path, monkeypatch):
    from services.worker.main import pause_container_for_reconnect

    (tmp_path / "container_task.json").write_text('{"container_id":"detached"}')
    events = []

    class FakeRunner:
        def __init__(self, config):
            assert config == {"memory": "512m"}

        def status(self, job):
            events.append(("status", job["container_id"]))
            return {"status": "running"}

        def pause(self, job):
            events.append(("pause", job["container_id"]))
            return {"status": "paused"}

    monkeypatch.setattr("services.worker.main.ContainerRunner", FakeRunner)
    state = pause_container_for_reconnect({"container": {"memory": "512m"}}, tmp_path)

    assert state == {"status": "paused"}
    assert events == [("status", "detached"), ("pause", "detached")]


def test_late_completion_receipt_fails_and_charges_actual_project_time(actual_worker):
    h = actual_worker
    h.stop(h.worker)
    _, node = h.project_node(seconds=0.25, timeout=10,
                            budget={"max_runs": 20, "seconds": 0.1, "allow_paid": False})
    run = h.launch(node)
    assert run["status"] == "queued"
    # The first worker tick dispatches the job and then sleeps for 0.4s. The
    # command finishes after its 0.1s reservation but before the next poll,
    # exercising the completed-receipt path that previously bypassed timeout.
    h.start_worker()
    stopped = h.terminal(run, timeout=10)
    assert stopped["status"] == "failed"
    assert "budget" in stopped["error"].lower()
    consumed = stopped["resource"]["elapsed_seconds"]
    assert consumed > 0.1
    assert consumed <= 0.85

    exhausted = h.client.post(f"/api/nodes/{node['id']}/run", json={"request_id": str(uuid.uuid4())})
    assert exhausted.status_code == 409
    assert exhausted.json()["detail"]["code"] == "TIME_BUDGET_EXHAUSTED"


def test_edit_triggered_cancel_records_consumed_time(actual_worker):
    h = actual_worker
    project, node = h.project_node(seconds=25, timeout=25,
                                   budget={"max_runs": 20, "seconds": 8, "allow_paid": False})
    run = h.launch(node)
    h.running(run)
    time.sleep(0.25)
    graph = h.request("GET", f"/api/projects/{project['id']}/graph")
    h.request("POST", f"/api/projects/{project['id']}/graph/commands", json={
        "request_id": str(uuid.uuid4()),
        "expected_revision": graph["revision"],
        "operation": "edit_node",
        "targets": [node["id"]],
        "params": {"instructions": "Updated while cancelling the active execution", "stop_current_run": True},
    })
    cancelled = h.terminal(run)
    assert cancelled["status"] == "cancelled"
    assert cancelled["resource"]["elapsed_seconds"] >= 0.2


def test_worker_restart_recovers_running_job_without_duplicate_execution(actual_worker):
    h = actual_worker
    _, node = h.project_node(seconds=4)
    run = h.launch(node)
    active = h.running(run)
    heartbeat = h.output(run) / "heartbeat.txt"
    wait_until(heartbeat.exists)
    h.stop(h.worker)
    before = int(heartbeat.read_text())
    time.sleep(0.5)
    assert int(heartbeat.read_text()) > before
    h.start_worker()
    complete = h.terminal(run)
    assert complete["status"] == "completed", complete
    assert complete["pid"] == active["pid"]
    assert complete["worker_id"] != active["worker_id"]


@pytest.mark.parametrize("exit_code", [0, 7])
@pytest.mark.parametrize("edited", [False, True])
def test_current_run_clears_stale_context_only_on_success(actual_worker, exit_code, edited):
    h = actual_worker
    _, node = h.project_node(seconds=0.1)
    if edited:
        assert h.terminal(h.launch(node))["status"] == "completed"
    h.request("PATCH", f"/api/nodes/{node['id']}", json={"config": {
        "kind": "command", "command": [sys.executable, "-c", f"raise SystemExit({exit_code})"],
    }})
    current = h.request("GET", f"/api/nodes/{node['id']}")
    assert current["context_stale"] is True
    run = h.launch(current)
    assert h.terminal(run)["status"] == ("completed" if exit_code == 0 else "failed")
    after = h.request("GET", f"/api/nodes/{node['id']}")
    assert after["latest_run_id"] == run["id"]
    assert after["result_revision"] == current["revision"]
    assert after["results_current"] is (exit_code == 0)
    assert after["context_stale"] is (exit_code != 0)


def test_old_revision_result_does_not_overwrite_edited_node(actual_worker):
    h = actual_worker
    _, node = h.project_node(seconds=2)
    run = h.launch(node)
    active = h.running(run)
    h.request("PATCH", f"/api/nodes/{node['id']}", json={"title": "Edited while running", "instructions": "New research content"})
    before = h.request("GET", f"/api/nodes/{node['id']}")
    assert before["revision"] > active["node_revision"]
    assert h.terminal(run)["status"] == "completed"
    after = h.request("GET", f"/api/nodes/{node['id']}")
    assert after["title"] == "Edited while running"
    assert after["instructions"] == "New research content"
    assert after["outputs"] == before["outputs"]
    assert after["deliverable_status"] == before["deliverable_status"]
    assert after["context_stale"] is True


def test_retry_of_edited_node_preserves_source_revision_and_current_result(actual_worker):
    h = actual_worker
    _, node = h.project_node(seconds=1)
    marker = h.directory / ("retry-source-" + str(uuid.uuid4()))
    # The marker's existence is checked before it is created so the first run
    # fails and the retry of the saved config can succeed.
    source_script = (
        "import pathlib,sys; marker=pathlib.Path(sys.argv[1]); existed=marker.exists(); "
        "print('OLD_CONFIG_SUCCESS' if existed else 'FIRST_OLD_CONFIG'); "
        "marker.touch(); sys.exit(0 if existed else 7)"
    )
    source_config = {"kind": "command", "command": [sys.executable, "-c", source_script, str(marker)], "timeout": 10}
    h.request("PATCH", f"/api/nodes/{node['id']}", json={"config": source_config, "expected_revision": 1})
    edited_node = h.request("GET", f"/api/nodes/{node['id']}")
    assert edited_node["revision"] == 1

    source = h.launch(edited_node)
    assert h.terminal(source)["status"] == "failed"
    failed_source = h.run(source)
    assert failed_source["node_revision"] == 1
    before_edit = h.request("GET", f"/api/nodes/{node['id']}")
    assert before_edit["latest_run_id"] == source["id"]

    edited_config = {"kind": "command", "command": [sys.executable, "-c", "print('EDITED_CURRENT_CONFIG')"], "timeout": 10}
    h.request("PATCH", f"/api/nodes/{node['id']}", json={"config": edited_config, "expected_revision": 2})
    current_before_retry = h.request("GET", f"/api/nodes/{node['id']}")
    assert current_before_retry["revision"] == 2
    preserved_fields = ("execution_status", "outputs", "deliverable_status", "latest_run_id",
                        "verification_status", "results_current", "last_run_id", "result_revision", "context_stale")
    preserved = {key: current_before_retry.get(key) for key in preserved_fields}

    retry = h.request("POST", f"/api/runs/{source['id']}/retry", json={"request_id": str(uuid.uuid4())})
    assert retry["node_revision"] == failed_source["node_revision"] == 1
    assert retry["config"]["command"] == source_config["command"]
    assert h.terminal(retry)["status"] == "completed"
    completed_retry = h.run(retry)
    assert completed_retry["exit_code"] == 0
    output = (h.output(retry) / "stdout.txt").read_text()
    assert "OLD_CONFIG_SUCCESS" in output

    current_after_retry = h.request("GET", f"/api/nodes/{node['id']}")
    assert current_after_retry["revision"] == 2
    assert current_after_retry["config"] == edited_config
    assert {key: current_after_retry.get(key) for key in preserved} == preserved
    assert current_after_retry.get("latest_run_id") != retry["id"]

    control = h.launch(current_after_retry)
    assert control["config"]["command"] == edited_config["command"]
    assert control["node_revision"] == 2
    assert h.terminal(control)["status"] == "completed"
    assert "EDITED_CURRENT_CONFIG" in (h.output(control) / "stdout.txt").read_text()
    current_after_control = h.request("GET", f"/api/nodes/{node['id']}")
    assert current_after_control["latest_run_id"] == control["id"]
    assert current_after_control["results_current"] is True
    assert current_after_control["result_revision"] == 2
    assert current_after_control["context_stale"] is False


def test_historical_retry_does_not_shadow_current_verified_producer(actual_worker):
    from test_research_verification_workflow import add_node, arithmetic_command, verification_config
    h = actual_worker
    project, node = h.project_node(seconds=0.2)
    marker = h.directory / ('historical-retry-' + str(uuid.uuid4()))
    old_config = {'kind': 'command', 'timeout': 10, 'command': [sys.executable, '-c',
        "import sys; from pathlib import Path; p=Path(sys.argv[1]); existed=p.exists(); p.touch(); sys.exit(0 if existed else 7)", str(marker)]}
    h.request('PATCH', f"/api/nodes/{node['id']}", json={'config': old_config, 'expected_revision': 1})
    source = h.launch(node)
    assert h.terminal(source)['status'] == 'failed'
    current_config = {'kind': 'experiment', 'command': arithmetic_command(500), 'timeout': 10}
    h.request('PATCH', f"/api/nodes/{node['id']}", json={'config': current_config, 'expected_revision': 2})
    current = h.launch(node)
    assert h.terminal(current)['status'] == 'completed'
    verifier = add_node(h, project, type='verification', title='Verify current revision', config=verification_config(node))
    checked = h.launch(verifier)
    assert h.terminal(checked)['status'] == 'completed'
    verdict = h.request('GET', f"/api/runs/{current['id']}/verification")
    assert verdict['verification_status'] == 'accepted', verdict

    historical = h.request('POST', f"/api/runs/{source['id']}/retry", json={'request_id': str(uuid.uuid4())})
    assert h.terminal(historical)['status'] == 'completed'
    assert historical['node_revision'] != current['node_revision']
    verdict = h.request('GET', f"/api/runs/{current['id']}/verification")
    assert verdict['verification_status'] == 'accepted', verdict
    rechecked = h.launch(verifier)
    assert rechecked['dependencies'] == [current['id']]
    assert h.terminal(rechecked)['status'] == 'completed'
    consumer = add_node(h, project, type='analysis', title='Consume current measurements',
        config={'kind': 'command', 'command': [sys.executable, '-c', "from pathlib import Path; assert Path('observed.json').is_file()"]},
        inputs=[{'node_id': node['id'], 'path': 'metrics.json', 'destination': 'observed.json'}])
    graph = h.request('GET', f"/api/projects/{project['id']}/graph")
    h.request('POST', f"/api/projects/{project['id']}/graph/commands", json={
        'request_id': str(uuid.uuid4()), 'expected_revision': graph['revision'], 'operation': 'add_dependency',
        'params': {'source': node['id'], 'target': consumer['id']}})
    consumed = h.launch(consumer)
    assert consumed['dependencies'] == [current['id']]
    assert h.terminal(consumed)['status'] == 'completed'


def test_retry_of_recreated_node_keeps_old_output_historical(actual_worker):
    h = actual_worker
    project, node = h.project_node(seconds=1)
    marker = h.directory / ("recreated-retry-" + str(uuid.uuid4()))
    old_config = {"kind": "command", "timeout": 10, "command": [sys.executable, "-c",
        "import sys; from pathlib import Path; p=Path(sys.argv[1]); existed=p.exists(); "
        "p.touch(); Path('sample.txt').write_text('old'); sys.exit(0 if existed else 7)",
        str(marker)]}
    new_config = {"kind": "command", "timeout": 10, "command": [sys.executable, "-c",
        "from pathlib import Path; Path('sample.txt').write_text('replacement')"]}
    graph_path = f"/api/projects/{project['id']}/graph"

    def command(operation, params, targets=()):
        graph = h.request("GET", graph_path)
        return h.request("POST", graph_path + "/commands", json={
            "request_id": str(uuid.uuid4()), "expected_revision": graph["revision"],
            "operation": operation, "targets": list(targets), "params": params,
        })

    def retry(run):
        retried = h.request("POST", f"/api/runs/{run['id']}/retry",
                            json={"request_id": str(uuid.uuid4())})
        assert h.terminal(retried)["status"] == "completed"
        assert (h.output(retried) / "workspace" / "sample.txt").read_text() == "old"
        return retried

    def current_node():
        return h.request("GET", f"/api/nodes/{node['id']}")

    command("delete_node", {}, [node["id"]])
    identity = {"id": node["id"], "branch_id": node["branch_id"], "type": "experiment"}
    command("add_node", {**identity, "title": "Original", "config": old_config})
    source = h.launch(node)
    assert h.terminal(source)["status"] == "failed"
    command("delete_node", {}, [node["id"]])
    command("add_node", {**identity, "title": "Replacement", "config": new_config})
    replacement = current_node()
    assert replacement["revision"] == source["node_revision"]

    historical = retry(source)
    fields = ("execution_status", "latest_run_id", "last_run_id", "results_current", "outputs", "config")
    assert {key: current_node().get(key) for key in fields} == {key: replacement.get(key) for key in fields}

    consumer = {"id": str(uuid.uuid4()), "type": "analysis", "title": "Read producer output",
                "config": {"kind": "command", "command": [sys.executable, "-c",
                    "from pathlib import Path; assert Path('input.txt').read_text() == 'replacement'"]},
                "inputs": [{"node_id": node["id"], "path": "sample.txt", "destination": "input.txt"}]}
    command("add_node", consumer)
    launch = h.client.post(f"/api/nodes/{consumer['id']}/run",
                           json={"request_id": str(uuid.uuid4()), "scope": "single"})
    assert launch.status_code == 409 and "INPUT_UNAVAILABLE" in launch.text, launch.text

    live = h.launch(node)
    assert h.terminal(live)["status"] == "completed"
    retry(historical)
    assert current_node()["last_run_id"] == live["id"]
    downstream = h.launch(consumer)
    assert downstream["dependencies"] == [live["id"]]
    assert h.terminal(downstream)["status"] == "completed"


def test_same_revision_retry_remains_current(actual_worker):
    h = actual_worker
    _, node = h.project_node(seconds=1)
    marker = h.directory / ("same-revision-retry-" + str(uuid.uuid4()))
    script = (
        "import pathlib,sys; marker=pathlib.Path(sys.argv[1]); existed=marker.exists(); "
        "print('RETRIED' if existed else 'FIRST'); marker.touch(); sys.exit(0 if existed else 7)"
    )
    config = {"kind": "command", "command": [sys.executable, "-c", script, str(marker)], "timeout": 10}
    h.request("PATCH", f"/api/nodes/{node['id']}", json={"config": config, "expected_revision": 1})
    current = h.request("GET", f"/api/nodes/{node['id']}")
    source = h.launch(current)
    assert h.terminal(source)["status"] == "failed"
    retry = h.request("POST", f"/api/runs/{source['id']}/retry", json={"request_id": str(uuid.uuid4())})
    assert retry["node_revision"] == source["node_revision"]
    assert h.terminal(retry)["status"] == "completed"
    latest = h.request("GET", f"/api/nodes/{node['id']}")
    assert latest["latest_run_id"] == retry["id"]
    assert latest["results_current"] is True


def test_idempotent_run_budget_timeout_and_measured_resources(actual_worker):
    h = actual_worker
    # Two timeouts must add up to more than the budget. Otherwise the last check
    # passes only when the worker itself is slow enough to use up the rest.
    _, node = h.project_node(seconds=12, timeout=2.2, budget={"max_runs": 1, "seconds": 4, "allow_paid": False})
    request_id = str(uuid.uuid4())
    run = h.launch(node, request_id)
    duplicate = h.launch(node, request_id)
    assert duplicate["id"] == run["id"]
    h.running(run)
    measured = wait_until(lambda: (r if (r := h.run(run)).get("resource", {}).get("rss_bytes", 0) else None))
    assert measured["resource"]["rss_bytes"] > 0
    assert measured["resource"]["elapsed_seconds"] > 0
    stopped = h.terminal(run)
    assert stopped["status"] == "failed"
    assert "budget" in stopped["error"].lower() or "timed out" in stopped["error"].lower()
    # A prior execution count is historical metadata, not a lifecycle limit.
    # The remaining actual time can still admit another run after max_runs=1.
    continued = h.launch(node)
    assert continued['id'] != run['id']
    continued = h.terminal(continued)
    assert continued['status'] == 'failed'
    exhausted = h.client.post(f"/api/nodes/{node['id']}/run", json={"request_id": str(uuid.uuid4())})
    assert exhausted.status_code == 409
    assert exhausted.json()["detail"]["code"] == "TIME_BUDGET_EXHAUSTED"


def test_exhausted_time_budget_blocks_actual_job_creation(actual_worker):
    h = actual_worker
    _, node = h.project_node(seconds=1, budget={"max_runs": 10, "seconds": 0, "allow_paid": False})
    response = h.client.post(f"/api/nodes/{node['id']}/run", json={"request_id": str(uuid.uuid4())})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "TIME_BUDGET_EXHAUSTED"


def test_dependent_run_reserves_only_remaining_project_time(actual_worker):
    h = actual_worker
    # Leave room for actual interpreter/worker startup under integration-suite
    # load. The consumer still exceeds and must obey the real project budget.
    project_seconds=6
    project, producer = h.project_node(seconds=0.6, budget={"max_runs": 20, "seconds": project_seconds, "allow_paid": False}, timeout=20)
    graph = h.request("GET", f"/api/projects/{project['id']}/graph")
    consumer_id = str(uuid.uuid4())
    created = h.request("POST", f"/api/projects/{project['id']}/graph/commands", json={
        "request_id": str(uuid.uuid4()),
        "expected_revision": graph["revision"],
        "operation": "add_node",
        "targets": [],
        "params": {
            "id": consumer_id,
            "branch_id": producer["branch_id"],
            "type": "experiment",
            "title": "Consumer runs after its producer",
            "config": {"kind": "command", "command": [sys.executable, "-c", "import time; time.sleep(12)"], "timeout": 10},
        },
    })
    h.request("POST", f"/api/projects/{project['id']}/graph/commands", json={
        "request_id": str(uuid.uuid4()),
        "expected_revision": created["graph"]["revision"],
        "operation": "add_dependency",
        "targets": [],
        "params": {"source": producer["id"], "target": consumer_id},
    })

    queued = h.request("POST", f"/api/nodes/{consumer_id}/run", json={"request_id": str(uuid.uuid4()), "scope": "ancestors"})
    producer_run = next(run for run in queued["runs"] if run["node_id"] == producer["id"])
    consumer_run = next(run for run in queued["runs"] if run["node_id"] == consumer_id)
    assert consumer_run["resource"]["time_budget"]["reservation_state"] == "deferred"
    assert consumer_run["config"]["timeout"] == 10

    h.running(producer_run)
    completed_producer = h.terminal(producer_run)
    assert completed_producer["status"] == "completed"
    started_consumer = wait_until(lambda: (r if (r := h.run(consumer_run)).get("resource", {}).get("time_budget", {}).get("reservation_state") == "held" else None))
    assert 0 < started_consumer["config"]["timeout"] < project_seconds
    assert started_consumer['config']['timeout']==pytest.approx(
        project_seconds-completed_producer['resource']['elapsed_seconds'])
    assert started_consumer["resource"]["time_budget"]["effective_total_timeout_seconds"] == started_consumer["config"]["timeout"]
    stopped_consumer = h.terminal(consumer_run, timeout=15)
    assert stopped_consumer["status"] == "failed"
    assert "budget" in stopped_consumer["error"].lower() or "timed out" in stopped_consumer["error"].lower()
    aggregate_elapsed = (completed_producer["resource"]["elapsed_seconds"] +
                         stopped_consumer["resource"]["elapsed_seconds"])
    # Real observed time includes the bounded worker poll/termination grace.
    assert project_seconds<=aggregate_elapsed<=project_seconds+.75


def test_paused_queued_job_stays_pending_and_does_not_occupy_process_slot(actual_worker):
    h = actual_worker
    h.stop(h.worker)
    _, node = h.project_node(seconds=0.5)
    run = h.launch(node)
    assert run["status"] == "queued"
    paused = h.control_request(f"/api/runs/{run['id']}/pause", json={})
    assert paused["status"] == "paused" and paused["pid"] is None
    h.start_worker()
    time.sleep(0.8)
    assert h.run(run)["status"] == "paused"
    _, other_node = h.project_node(seconds=0.5)
    other = h.launch(other_node)
    h.running(other)
    assert h.terminal(other)["status"] == "completed"
    h.control_request(f"/api/runs/{run['id']}/resume", json={})
    h.running(run)
    assert h.terminal(run)["status"] == "completed"


def test_missing_deferred_producer_file_blocks_consumer_before_process_start(actual_worker):
    h = actual_worker
    project, producer = h.project_node(seconds=0.5)
    graph = h.request("GET", f"/api/projects/{project['id']}/graph")
    consumer_id = str(uuid.uuid4())
    created = h.request("POST", f"/api/projects/{project['id']}/graph/commands", json={"request_id": str(uuid.uuid4()), "expected_revision": graph["revision"], "operation": "add_node", "targets": [], "params": {"id": consumer_id, "branch_id": producer["branch_id"], "type": "experiment", "title": "Requires real produced file", "inputs": [{"node_id": producer["id"], "path": "never_produced.txt", "destination": "input.txt"}], "config": {"kind": "command", "command": [sys.executable, "-c", "from pathlib import Path; Path('consumer_started.txt').write_text('unexpected')"]}}})
    launched = h.request("POST", f"/api/nodes/{consumer_id}/run", json={"request_id": str(uuid.uuid4()), "scope": "ancestors"})
    runs = launched["runs"]
    producer_run = next(r for r in runs if r["node_id"] == producer["id"])
    consumer_run = next(r for r in runs if r["node_id"] == consumer_id)
    h.running(producer_run)
    assert h.terminal(producer_run)["status"] == "completed"
    blocked = wait_until(lambda: (r if (r := h.run(consumer_run))["status"] == "waiting_input" else None))
    assert blocked["pid"] is None
    assert "never_produced.txt" in blocked["error"]
    assert not (h.output(consumer_run) / "workspace" / "consumer_started.txt").exists()


def test_successful_current_descendant_consumes_rerun_before_affected_scope(actual_worker):
    h = actual_worker
    project = h.request("POST", "/api/projects", json={
        "name": "Consume rerun after current success",
        "budget": {"max_runs": 10, "seconds": 60, "allow_paid": False},
    })
    graph = h.request("GET", f"/api/projects/{project['id']}/graph")
    branch_id = graph["branches"][0]["id"]

    def add_command_node(title, command):
        current = h.request("GET", f"/api/projects/{project['id']}/graph")
        node_id = str(uuid.uuid4())
        result = h.request("POST", f"/api/projects/{project['id']}/graph/commands", json={
            "request_id": str(uuid.uuid4()),
            "expected_revision": current["revision"],
            "operation": "add_node",
            "params": {
                "id": node_id,
                "branch_id": branch_id,
                "type": "experiment",
                "title": title,
                "config": {"kind": "command", "command": command, "timeout": 10},
            },
        })
        return next(node for node in result["graph"]["nodes"] if node["id"] == node_id)

    root = add_command_node("Root", [sys.executable, "-c", "print('root')"])
    root_run = h.launch(root)
    assert h.terminal(root_run)["status"] == "completed"

    child = add_command_node("Child", [sys.executable, "-c", "print('child')"])
    current = h.request("GET", f"/api/projects/{project['id']}/graph")
    h.request("POST", f"/api/projects/{project['id']}/graph/commands", json={
        "request_id": str(uuid.uuid4()),
        "expected_revision": current["revision"],
        "operation": "add_dependency",
        "params": {"source": root["id"], "target": child["id"]},
    })

    child_run = h.launch(child)
    assert h.terminal(child_run)["status"] == "completed"
    current = h.request("GET", f"/api/projects/{project['id']}/graph")
    completed_child = next(node for node in current["nodes"] if node["id"] == child["id"])
    assert completed_child["results_current"] is True
    assert completed_child.get("needs_rerun") is not True, completed_child

    affected = h.request("POST", f"/api/nodes/{root['id']}/run", json={
        "request_id": str(uuid.uuid4()), "scope": "affected",
    })
    scheduled = affected.get("runs", [affected])
    assert [run["node_id"] for run in scheduled] == [root["id"]]


@pytest.mark.parametrize("node_type", ["experiment", "figure", "paper"])
def test_upstream_invalidation_after_enqueue_preserves_descendant_rerun(actual_worker, node_type):
    h = actual_worker
    project = h.request("POST", "/api/projects", json={
        "name": "Preserve invalidation after enqueue",
        "budget": {"max_runs": 12, "seconds": 90, "allow_paid": False},
    })
    graph = h.request("GET", f"/api/projects/{project['id']}/graph")
    branch_id = graph["branches"][0]["id"]

    def add_command_node(title, command, kind="experiment"):
        current = h.request("GET", f"/api/projects/{project['id']}/graph")
        node_id = str(uuid.uuid4())
        result = h.request("POST", f"/api/projects/{project['id']}/graph/commands", json={
            "request_id": str(uuid.uuid4()),
            "expected_revision": current["revision"],
            "operation": "add_node",
            "params": {
                "id": node_id,
                "branch_id": branch_id,
                "type": kind,
                "title": title,
                "config": {"kind": "command", "command": command, "timeout": 10},
            },
        })
        return next(node for node in result["graph"]["nodes"] if node["id"] == node_id)

    def edit_node(node_id, command):
        current = h.request("GET", f"/api/projects/{project['id']}/graph")
        return h.request("POST", f"/api/projects/{project['id']}/graph/commands", json={
            "request_id": str(uuid.uuid4()),
            "expected_revision": current["revision"],
            "operation": "edit_node",
            "targets": [node_id],
            "params": {"config": {"kind": "command", "command": command, "timeout": 10}},
        })

    root = add_command_node("Upstream", [sys.executable, "-c", "print('root v1')"])
    assert h.terminal(h.launch(root))["status"] == "completed"
    child = add_command_node("Descendant", [sys.executable, "-c", "import time; time.sleep(1.5); print('child')"], node_type)
    current = h.request("GET", f"/api/projects/{project['id']}/graph")
    h.request("POST", f"/api/projects/{project['id']}/graph/commands", json={
        "request_id": str(uuid.uuid4()),
        "expected_revision": current["revision"],
        "operation": "add_dependency",
        "params": {"source": root["id"], "target": child["id"]},
    })
    accepted_child_run = h.launch(child)
    assert h.terminal(accepted_child_run)["status"] == "completed"

    child_run = h.launch(child)
    h.running(child_run)
    edit_node(root["id"], [sys.executable, "-c", "print('root v2')"])
    assert h.terminal(child_run)["status"] == "completed"

    current = h.request("GET", f"/api/projects/{project['id']}/graph")
    current_child = next(node for node in current["nodes"] if node["id"] == child["id"])
    assert bool(current_child.get("needs_rerun")) == (node_type == "experiment"), current_child
    assert current_child["deliverable_status"] == "needs_update", current_child
    assert current_child.get("results_current") is False, current_child
    assert current_child["context_stale"] is True, current_child
    assert current_child.get("last_run_id") == accepted_child_run["id"], current_child
    assert current_child["outputs"][0]["id"] == accepted_child_run["id"], current_child

    affected = h.request("POST", f"/api/nodes/{root['id']}/run", json={
        "request_id": str(uuid.uuid4()), "scope": "affected",
    })
    scheduled = affected.get("runs", [affected])
    assert child["id"] in [run["node_id"] for run in scheduled]



@pytest.mark.parametrize("node_type", ["figure", "paper"])
def test_restart_does_not_promote_invalidated_first_refresh_result(actual_worker, node_type):
    from test_research_verification_workflow import add_node
    h = actual_worker
    project = h.request("POST", "/api/projects", json={
        "name": "First refresh result remains stale after restart", "mode": "manual",
        "budget": {"max_runs": 12, "seconds": 90, "allow_paid": False},
    })
    source = add_node(h, project, type="experiment", title="Source", config={
        "kind": "command", "command": [sys.executable, "-c", "print('source v1')"], "timeout": 10})
    child = add_node(h, project, type=node_type, title="First refresh", config={
        "kind": "command", "command": [sys.executable, "-c", "import time; time.sleep(1.5); print('old snapshot')"], "timeout": 10})
    graph = h.request("GET", f"/api/projects/{project['id']}/graph")
    h.request("POST", f"/api/projects/{project['id']}/graph/commands", json={
        "request_id": str(uuid.uuid4()), "expected_revision": graph["revision"], "operation": "add_dependency",
        "params": {"source": source["id"], "target": child["id"], "relation": "evidence"}})
    run = h.launch(child)
    assert not run["dependencies"]  # Evidence propagation is not an execution dependency.
    h.running(run)
    h.request("PATCH", f"/api/nodes/{source['id']}", json={"config": {
        "kind": "command", "command": [sys.executable, "-c", "print('source v2')"], "timeout": 10}})
    assert h.terminal(run)["status"] == "completed"
    before = h.request("GET", f"/api/nodes/{child['id']}")
    assert before.get("results_current") is False, before
    assert before["deliverable_status"] == "needs_update", before
    assert not before.get("result_revision") and not before["outputs"], before

    h.stop(h.worker)
    h.start_worker()
    # A real command completion establishes that startup reconciliation finished.
    assert h.terminal(h.launch(source))["status"] == "completed"
    after = h.request("GET", f"/api/nodes/{child['id']}")
    assert after.get("results_current") is False, after
    assert after["context_stale"] is True, after
    assert after["deliverable_status"] == "needs_update", after
    assert not after.get("result_revision") and not after["outputs"], after
    assert after["latest_run_id"] == run["id"]


def test_failed_current_run_keeps_rerun_marker(actual_worker):
    h = actual_worker
    project = h.request("POST", "/api/projects", json={
        "name": "Keep rerun marker after failure",
        "budget": {"max_runs": 5, "seconds": 30, "allow_paid": False},
    })
    graph = h.request("GET", f"/api/projects/{project['id']}/graph")
    node_id = str(uuid.uuid4())
    created = h.request("POST", f"/api/projects/{project['id']}/graph/commands", json={
        "request_id": str(uuid.uuid4()),
        "expected_revision": graph["revision"],
        "operation": "add_node",
        "params": {
            "id": node_id,
            "branch_id": graph["branches"][0]["id"],
            "type": "experiment",
            "title": "Fails without satisfying the rerun",
            "config": {"kind": "command", "command": [sys.executable, "-c", "raise SystemExit(7)"]},
        },
    })
    node = next(value for value in created["graph"]["nodes"] if value["id"] == node_id)
    run = h.launch(node)
    assert h.terminal(run)["status"] == "failed"
    current = h.request("GET", f"/api/projects/{project['id']}/graph")
    failed_node = next(value for value in current["nodes"] if value["id"] == node_id)
    assert failed_node["results_current"] is False
    assert failed_node.get("needs_rerun") is True


def test_latest_same_revision_failure_rearms_rerun_for_affected_scope(actual_worker):
    h = actual_worker
    project = h.request("POST", "/api/projects", json={
        "name": "Rearm rerun after a same-revision failure",
        "budget": {"max_runs": 8, "seconds": 60, "allow_paid": False},
    })
    graph = h.request("GET", f"/api/projects/{project['id']}/graph")
    branch_id = graph["branches"][0]["id"]

    def add_command_node(title, command):
        current = h.request("GET", f"/api/projects/{project['id']}/graph")
        node_id = str(uuid.uuid4())
        created = h.request("POST", f"/api/projects/{project['id']}/graph/commands", json={
            "request_id": str(uuid.uuid4()),
            "expected_revision": current["revision"],
            "operation": "add_node",
            "params": {
                "id": node_id,
                "branch_id": branch_id,
                "type": "experiment",
                "title": title,
                "config": {"kind": "command", "command": command, "timeout": 10},
            },
        })
        return next(node for node in created["graph"]["nodes"] if node["id"] == node_id)

    root = add_command_node("Root", [sys.executable, "-c", "print('root')"])
    child = add_command_node("Child", [sys.executable, "-c", "print('child')"])
    grandchild = add_command_node("Grandchild", [sys.executable, "-c", "print('grandchild')"])
    current = h.request("GET", f"/api/projects/{project['id']}/graph")
    h.request("POST", f"/api/projects/{project['id']}/graph/commands", json={
        "request_id": str(uuid.uuid4()),
        "expected_revision": current["revision"],
        "operation": "add_dependency",
        "params": {"source": root["id"], "target": child["id"]},
    })
    current = h.request("GET", f"/api/projects/{project['id']}/graph")
    h.request("POST", f"/api/projects/{project['id']}/graph/commands", json={
        "request_id": str(uuid.uuid4()),
        "expected_revision": current["revision"],
        "operation": "add_dependency",
        "params": {"source": child["id"], "target": grandchild["id"]},
    })

    assert h.terminal(h.launch(root))["status"] == "completed"
    first_success = h.launch(child)
    assert h.terminal(first_success)["status"] == "completed"
    first_grandchild_success = h.launch(grandchild)
    assert h.terminal(first_grandchild_success)["status"] == "completed"
    after_success = h.request("GET", f"/api/projects/{project['id']}/graph")
    successful_child = next(node for node in after_success["nodes"] if node["id"] == child["id"])
    assert successful_child["results_current"] is True
    assert successful_child.get("needs_rerun") is not True

    control = h.request("POST", f"/api/nodes/{root['id']}/run", json={
        "request_id": str(uuid.uuid4()), "scope": "affected",
    })
    control_runs = control.get("runs", [control])
    assert [run["node_id"] for run in control_runs] == [root["id"]]
    assert h.terminal(control_runs[0])["status"] == "completed"

    failed = h.request("POST", f"/api/nodes/{child['id']}/run", json={
        "request_id": str(uuid.uuid4()),
        "scope": "single",
        "config": {"kind": "command", "command": [sys.executable, "-c", "raise SystemExit(7)"], "timeout": 10},
    })
    assert h.terminal(failed)["status"] == "failed"

    after_failure = h.request("GET", f"/api/projects/{project['id']}/graph")
    failed_child = next(node for node in after_failure["nodes"] if node["id"] == child["id"])
    assert failed_child["latest_run_id"] == failed["id"]
    assert failed_child["results_current"] is False
    assert failed_child.get("needs_rerun") is True, failed_child
    stale_grandchild = next(node for node in after_failure["nodes"] if node["id"] == grandchild["id"])
    assert stale_grandchild["results_current"] is False, stale_grandchild
    assert stale_grandchild["deliverable_status"] == "needs_update", stale_grandchild
    assert stale_grandchild.get("needs_rerun") is True, stale_grandchild

    affected = h.request("POST", f"/api/nodes/{root['id']}/run", json={
        "request_id": str(uuid.uuid4()), "scope": "affected",
    })
    affected_runs = affected.get("runs", [affected])
    run_by_node = {run["node_id"]: run for run in affected_runs}
    assert child["id"] in run_by_node
    assert grandchild["id"] in run_by_node
    assert run_by_node[grandchild["id"]]["dependencies"] == [run_by_node[child["id"]]["id"]]
    for run in affected_runs:
        assert h.terminal(run)["status"] == "completed"
    after_recovery = h.request("GET", f"/api/projects/{project['id']}/graph")
    current_grandchild = next(node for node in after_recovery["nodes"] if node["id"] == grandchild["id"])
    assert current_grandchild["results_current"] is True, current_grandchild
    assert current_grandchild["latest_run_id"] == run_by_node[grandchild["id"]]["id"]


def test_stale_run_does_not_consume_rerun_marker_or_promote_results(actual_worker):
    h = actual_worker
    project = h.request("POST", "/api/projects", json={
        "name": "Keep rerun marker after stale run",
        "budget": {"max_runs": 5, "seconds": 30, "allow_paid": False},
    })
    graph = h.request("GET", f"/api/projects/{project['id']}/graph")
    node_id = str(uuid.uuid4())
    initial_config = {"kind": "command", "command": [sys.executable, "-c", "import time; time.sleep(1.2)"]}
    created = h.request("POST", f"/api/projects/{project['id']}/graph/commands", json={
        "request_id": str(uuid.uuid4()),
        "expected_revision": graph["revision"],
        "operation": "add_node",
        "params": {
            "id": node_id,
            "branch_id": graph["branches"][0]["id"],
            "type": "experiment",
            "title": "Becomes stale while running",
            "config": initial_config,
        },
    })
    node = next(value for value in created["graph"]["nodes"] if value["id"] == node_id)
    run = h.launch(node)
    h.running(run)
    current = h.request("GET", f"/api/projects/{project['id']}/graph")
    h.request("POST", f"/api/projects/{project['id']}/graph/commands", json={
        "request_id": str(uuid.uuid4()),
        "expected_revision": current["revision"],
        "operation": "edit_node",
        "targets": [node_id],
        "params": {"config": {"kind": "command", "command": [sys.executable, "-c", "print('new revision')"]}},
    })
    assert h.terminal(run)["status"] == "completed"
    current = h.request("GET", f"/api/projects/{project['id']}/graph")
    stale_node = next(value for value in current["nodes"] if value["id"] == node_id)
    assert stale_node.get("needs_rerun") is True
    assert stale_node.get("results_current") is not True


@pytest.mark.parametrize("stage", ["after_model", "before_tool"])
def test_real_debug_checkpoint_can_edit_payload_then_resume(actual_worker, stage):
    h = actual_worker
    _, node = h.project_node(seconds=0.3)
    command = [sys.executable, str(WORKLOAD), "--seconds", "0.3", "--checkpoint", stage]
    h.request("PATCH", f"/api/nodes/{node['id']}", json={"config": {"kind": "command", "command": command, "timeout": 20}})
    run = h.launch(node)
    stopped = wait_until(lambda: (r if (r := h.run(run))["status"] == "waiting_input" and r["resource"].get("checkpoint") else None))
    h.run_processes.append((stopped["pid"], stopped["process_created"]))
    assert stopped["resource"]["checkpoint"]["stage"] == stage
    wait_until(lambda: psutil.Process(stopped["pid"]).status() == psutil.STATUS_STOPPED)
    override = {"text": "owner edited callback payload"} if stage == "after_model" else {"tool": "write_file", "arguments": {"path": "checkpoint_output.txt", "content": "owner edited callback payload"}}
    h.request("PATCH", f"/api/runs/{run['id']}/checkpoint", json={"payload": override})
    h.control_request(f"/api/runs/{run['id']}/resume", json={})
    completed = h.terminal(run)
    assert completed["status"] == "completed", completed
    assert completed["metrics"]["checkpoint_value"] == override
    assert json.loads((h.output(run) / "checkpoint_return.json").read_text()) == override
    if stage == "before_tool":
        assert (h.output(run) / "workspace" / "checkpoint_output.txt").read_text() == "owner edited callback payload"


def test_cancel_at_real_debug_checkpoint_terminates_stopped_process(actual_worker):
    h = actual_worker
    _, node = h.project_node(seconds=0.3)
    command = [sys.executable, str(WORKLOAD), "--seconds", "0.3", "--checkpoint", "before_tool"]
    h.request("PATCH", f"/api/nodes/{node['id']}", json={"config": {"kind": "command", "command": command, "timeout": 20}})
    run = h.launch(node)
    stopped = wait_until(lambda: (r if (r := h.run(run))["status"] == "waiting_input" and r["resource"].get("checkpoint") else None))
    h.run_processes.append((stopped["pid"], stopped["process_created"]))
    h.control_request(f"/api/runs/{run['id']}/cancel", json={})
    wait_until(lambda: not psutil.pid_exists(stopped["pid"]) or psutil.Process(stopped["pid"]).status() == psutil.STATUS_ZOMBIE)
    assert h.run(run)["status"] == "cancelled"
    assert not (h.output(run) / "workspace" / "checkpoint_output.txt").exists()


@pytest.mark.parametrize('stage', ['rerun_completed', 'rerun_running'])
def test_lineage_marks_only_the_authoritative_same_revision_result(actual_worker, stage):
    h = actual_worker
    _, node = h.project_node(seconds=.1)
    node_url = f"/api/nodes/{node['id']}"

    def launch(score, delay=0, exit_code=0):
        script = (f"import json,time; from pathlib import Path; time.sleep({delay}); "
                  f"Path('metrics.json').write_text(json.dumps({{'score': {score}}})); "
                  f"raise SystemExit({exit_code})")
        return h.request('POST', node_url + '/run', json={'request_id': str(uuid.uuid4()),
            'scope': 'single', 'config': {'kind': 'command',
                'command': [sys.executable, '-c', script], 'timeout': 20}})

    def lineage(run):
        row = next(item for item in h.request('GET', f"/api/runs/{run['id']}/lineage")['runs']
                   if item['id'] == run['id'])
        return row

    first = h.terminal(launch(1))
    assert first['status'] == 'completed'
    assert lineage(first)['current'] is True
    second = launch(99, delay=3 if stage == 'rerun_running' else 0)
    assert second['node_revision'] == first['node_revision']
    if stage == 'rerun_running':
        h.running(second)
        pending = h.request('GET', node_url)
        assert pending['latest_run_id'] == second['id']
        assert pending['last_run_id'] == first['id']
        assert pending['results_current'] is True
        assert lineage(first)['current'] is True
        assert lineage(second)['current'] is False

    second = h.terminal(second)
    assert second['status'] == 'completed'
    current = h.request('GET', node_url)
    assert current['revision'] == first['node_revision']
    assert current['latest_run_id'] == current['last_run_id'] == second['id']
    previous, replacement = lineage(first), lineage(second)
    assert previous['metrics']['score'] == 1
    assert replacement['metrics']['score'] == 99
    assert previous['current'] is False
    assert replacement['current'] is True

    # A failed replacement is an actual attempt, not a current result.
    failed = h.terminal(launch(100, exit_code=7))
    assert failed['status'] == 'failed'
    assert h.request('GET', node_url)['results_current'] is False
    assert all(lineage(run)['current'] is False for run in (first, second, failed))


def test_lineage_keeps_a_saved_file_visible_after_working_file_is_removed(actual_worker):
    h = actual_worker
    project, node = h.project_node(seconds=1)
    project_id = project["id"]
    branch = h.request("GET", f"/api/projects/{project_id}/graph")["branches"][0]
    path = str(Path(branch["workspace"]) / "input.csv")
    original_content = "sample,value\nexample,2\n"
    endpoint = f"/api/projects/{project_id}/file"
    h.request("PUT", endpoint, json={"path": path, "content": original_content, "expected_revision": 0})

    run = h.terminal(h.launch(node))
    assert run["status"] == "completed"
    saved = h.output(run) / "workspace" / "input.csv"
    assert saved.read_text() == original_content
    lineage_url = f"/api/runs/{run['id']}/lineage"

    def record():
        return next(item for item in h.request("GET", lineage_url)["runs"] if item["id"] == run["id"])

    matched = record()
    assert matched["current"] is True
    assert {"path": "input.csv", "current": True, "status": "matches_working_file"} in matched["source_freshness"]

    h.request("DELETE", endpoint, params={"path": path})
    missing = record()
    assert missing["current"] == matched["current"]
    assert {"path": "input.csv", "current": False, "status": "missing_from_working_workspace"} in missing["source_freshness"]
    assert any(item["path"].endswith("/workspace/input.csv") for item in missing["files"])
    assert saved.read_text() == original_content


def test_split_preserves_explicit_first_input_actual_worker(actual_worker):
    h = actual_worker
    project = h.request("POST", "/api/projects", json={
        "name": "Split output rebinding",
        "goal": "Keep file inputs connected after splitting a producer",
        "budget": {"max_runs": 8, "seconds": 120, "allow_paid": False},
    })
    graph_path = f"/api/projects/{project['id']}/graph"

    def graph_command(operation, params, targets=()):
        graph = h.request("GET", graph_path)
        return h.request("POST", graph_path + "/commands", json={
            "request_id": str(uuid.uuid4()), "expected_revision": graph["revision"],
            "operation": operation, "targets": list(targets), "params": params,
        })

    def step(title, source, **fields):
        return {"id": str(uuid.uuid4()), "type": "experiment", "title": title,
                "config": {"kind": "command", "command": [sys.executable, "-c", source]},
                **fields}

    def run(node):
        result = h.terminal(h.launch(node))
        assert result["status"] == "completed", result
        return h.output(result) / "workspace"

    old = step("Old", "from pathlib import Path; Path('sample.csv').write_text('7')")
    new = step("New", "from pathlib import Path; Path('sample.csv').write_text('99')")
    script = "from pathlib import Path; Path('checked.txt').write_text(Path('input.csv').read_text())"
    binding = {"node_id": old["id"], "path": "sample.csv", "destination": "input.csv"}
    original = step("Original", script, inputs=[binding])
    for node in (old, new, original):
        graph_command("add_node", node)
    run(old)
    run(new)
    assert (run(original) / "checked.txt").read_text() == "7"
    replacement = {**binding, "node_id": new["id"]}
    first, last = [step(title, script, inputs=[replacement]) for title in ("First", "Last")]
    result = graph_command("split_node", {"parts": [first, last]}, [original["id"]])
    nodes = {node["id"]: node for node in result["graph"]["nodes"]}
    for node in (first, last):
        assert nodes[node["id"]]["inputs"] == [replacement]
        assert (run(node) / "checked.txt").read_text() == "99"
