"""Scientific revision receipts must distinguish JSON flags from numbers."""

from tests import test_intervention_worker
from tests.test_api import create

intervention_harness = test_intervention_worker.intervention_harness


def test_protocol_replay_preserves_json_types(intervention_harness):
    h = intervention_harness
    h.start_api()
    project = create(h.client)
    path = f"/api/projects/{project['id']}/evaluation-protocols"
    definition = {"dataset": "D", "split": "test", "dataset_version": True, "seeds": [1]}
    body = {"request_id": "protocol-replay", "protocol_id": "fixture", "definition": definition}
    original = h.request("POST", path, json=body)

    changed = {**definition, "dataset_version": 1}
    conflict = h.client.post(path, json={**body, "definition": changed})
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "REQUEST_ID_CONFLICT"

    equivalent = {"seeds": [1.0], "dataset_version": True, "split": "test", "dataset": "D"}
    assert h.request("POST", path, json={**body, "definition": equivalent}) == original
    assert h.request("GET", path) == [original]


def test_goal_replay_distinguishes_nested_flags_from_zero(intervention_harness):
    h = intervention_harness
    h.start_api()
    project = create(h.client)
    path = f"/api/projects/{project['id']}/goal-contract/versions"
    body = {"request_id": "goal-replay", "contract": {"selection": [False]}}
    original = h.request("POST", path, json=body)

    conflict = h.client.post(path, json={**body, "contract": {"selection": [0]}})
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "REQUEST_ID_CONFLICT"
    assert h.request("POST", path, json=body) == original
