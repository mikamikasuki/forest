"""Task input receipts must identify the source of the materialized bytes."""
import json

import pytest

from research.agents.processes import file_metadata
from services.worker.execute import prepare_task_workspace


def test_explicit_override_receipt_matches_materialized_inputs(tmp_path):
    original = tmp_path / 'branches/original'
    nearer = tmp_path / 'branches/nearer'
    fork = tmp_path / 'branches/fork'
    producer = tmp_path / 'runs/producer/workspace'
    output = tmp_path / 'runs/consumer'
    for directory in (original, nearer, fork, producer, output / 'workspace'):
        directory.mkdir(parents=True)
    (original / 'score.csv').write_text('score\n1\n')
    (nearer / 'score.csv').write_text('score\n2\n')
    (producer / 'score.csv').write_text('score\n99\n')
    (original / 'branch-only.csv').write_text('branch original')
    (nearer / 'branch-only.csv').write_text('branch nearer')
    (producer / 'explicit-only.csv').write_text('explicit')

    def binding(source, destination):
        return {'source_path': source.relative_to(tmp_path).as_posix(),
                'destination': destination}

    config = {
        'resolved_inputs': [
            binding(producer / 'score.csv', 'score.csv'),
            binding(producer / 'explicit-only.csv', 'explicit-only.csv'),
        ],
        'resolved_branch_references': [
            binding(original / 'score.csv', 'score.csv'),
            binding(nearer / 'score.csv', 'score.csv'),
            binding(original / 'branch-only.csv', 'branch-only.csv'),
            binding(nearer / 'branch-only.csv', 'branch-only.csv'),
        ],
    }
    prepare_task_workspace(tmp_path, fork, output, config)
    receipt_path = output / 'workspace_preparation.json'
    receipt = json.loads(receipt_path.read_text())
    assert receipt['status'] == 'completed'
    expected = {
        'score.csv': producer / 'score.csv',
        'branch-only.csv': nearer / 'branch-only.csv',
        'explicit-only.csv': producer / 'explicit-only.csv',
    }
    assert set(receipt['input_references']) == set(expected)
    for destination, source in expected.items():
        copied = output / 'workspace' / destination
        expected_path = source.relative_to(tmp_path).as_posix()
        assert copied.read_bytes() == source.read_bytes()
        entry = receipt['input_references'][destination]
        assert entry['source_path'] == expected_path
        assert entry['path'] == str(copied)
        assert all(entry[key] == value for key, value in file_metadata(copied).items())
        assert receipt['source_origins'][destination] == [str(source.resolve())]

    # A completed receipt is reused rather than overwritten on preparation retry.
    prepare_task_workspace(tmp_path, fork, output, config)
    assert json.loads(receipt_path.read_text()) == receipt


def test_explicit_override_does_not_bypass_inherited_origin_preflight(tmp_path):
    inherited = tmp_path / 'inherited.csv'
    explicit = tmp_path / 'explicit.csv'
    inherited.write_text('denied')
    explicit.write_text('allowed')
    fork = tmp_path / 'branches/fork'
    output = tmp_path / 'runs/consumer'
    fork.mkdir(parents=True)
    (output / 'workspace').mkdir(parents=True)
    config = {
        'resolved_inputs': [{'source_path': 'explicit.csv', 'destination': 'score.csv'}],
        'resolved_branch_references': [{'source_path': 'inherited.csv', 'destination': 'score.csv'}],
        'denied_readonly_paths': [str(inherited)],
    }
    with pytest.raises(PermissionError, match='denied origin'):
        prepare_task_workspace(tmp_path, fork, output, config)
    assert not (output / 'workspace' / 'score.csv').exists()
    assert not (output / 'workspace_preparation.json').exists()
