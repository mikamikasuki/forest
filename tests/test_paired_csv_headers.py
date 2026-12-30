"""Regression checks for paired CSV header validation."""

import io
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from research.validation.statistics import paired_csv


def paired_options(**overrides):
    options = {
        'unit_column': 'unit',
        'baseline_column': 'baseline',
        'candidate_column': 'candidate',
        'bootstrap_samples': 100,
    }
    options.update(overrides)
    return options


@pytest.mark.parametrize(
    'csv_text',
    [
        'unit,baseline,candidate,candidate\nu1,10,9,100\nu2,10,9,100\n',
        'unit,unit,baseline,candidate\nu1,100,10,9\nu2,100,10,9\n',
        'unit,baseline,baseline,candidate\nu1,10,100,9\nu2,10,100,9\n',
        'unit,baseline,candidate,metadata,metadata\nu1,10,9,a,b\nu2,10,9,c,d\n',
        '"unit","baseline","candidate","candidate"\nu1,10,9,100\nu2,10,9,100\n',
    ],
)
def test_duplicate_decoded_headers_fail_before_output(tmp_path, csv_text):
    source = tmp_path / 'paired.csv'
    output = tmp_path / 'metrics.json'
    sentinel = b'preserve this existing result'
    source.write_text(csv_text)
    output.write_bytes(sentinel)

    with pytest.raises(ValueError, match='Duplicate CSV column names'):
        paired_csv(source, output=output, **paired_options())

    assert output.read_bytes() == sentinel


def test_duplicate_headers_fail_for_input_stream_without_closing_it(tmp_path):
    stream = io.StringIO('unit,baseline,candidate,candidate\nu1,10,9,100\nu2,10,9,100\n')
    output = tmp_path / 'metrics.json'
    sentinel = b'preserve this existing result'
    output.write_bytes(sentinel)

    with pytest.raises(ValueError, match='Duplicate CSV column names'):
        paired_csv(tmp_path / 'retained.csv', input_stream=stream, output=output, **paired_options())

    assert not stream.closed
    assert stream.tell() > 0
    assert output.read_bytes() == sentinel


@pytest.mark.parametrize(
    ('csv_text', 'line'),
    [
        ('unit,baseline,candidate\nu1,10,9,100\nu2,10,9\n', 2),
        ('unit,baseline,candidate\nu1,10,9\nu2,10,9,100\n', 3),
        ('unit,baseline,candidate,metadata\nu1,10,9\nu2,10,9,b\n', 2),
        ('unit,baseline,candidate\nu1,10\nu2,10,9\n', 2),
    ],
)
def test_malformed_row_width_fails_before_output(tmp_path, csv_text, line):
    source = tmp_path / 'paired.csv'
    output = tmp_path / 'metrics.json'
    sentinel = b'preserve this existing result'
    source.write_text(csv_text)
    output.write_bytes(sentinel)

    with pytest.raises(ValueError, match=rf'CSV row {line} width differs from its header'):
        paired_csv(source, output=output, **paired_options())

    assert output.read_bytes() == sentinel


@pytest.mark.parametrize('last_score', ['"100', '"1"00'])
def test_malformed_quoting_fails_before_output(tmp_path, last_score):
    source = tmp_path / 'paired.csv'
    source.write_text(f'unit,baseline,candidate\na,0,1\nb,0,{last_score}\n')
    output = tmp_path / 'metrics.json'
    output.write_bytes(b'previous result')

    with pytest.raises(ValueError, match='Malformed paired CSV'):
        paired_csv(source, direction='higher', output=output, **paired_options())

    assert output.read_bytes() == b'previous result'


def test_quoted_scores_and_multiline_units_are_valid(tmp_path):
    stream = io.StringIO('unit,baseline,candidate\n"a,\n1",0,"1"\n"b""2",0,"100"\n')
    result = paired_csv(tmp_path / 'paired.csv', input_stream=stream, direction='higher', **paired_options())
    assert result['improvement'] == 50.5
    assert not stream.closed


def test_valid_quoted_and_empty_metadata_keep_expected_result(tmp_path):
    stream = io.StringIO('unit,baseline,candidate,metadata\nu1,10,9,"a,b"\nu2,10,9,\n')

    result = paired_csv(tmp_path / 'retained.csv', input_stream=stream, **paired_options())

    assert result['improvement'] == 1.0
    assert not stream.closed


def test_distinct_headers_keep_expected_lower_direction_result(tmp_path):
    source = tmp_path / 'paired.csv'
    source.write_text('unit,baseline,candidate,metadata\nu1,10,9,a\nu2,10,9,b\n')

    result = paired_csv(source, **paired_options())

    assert result['baseline_mean'] == 10.0
    assert result['candidate_mean'] == 9.0
    assert result['improvement'] == 1.0


def test_distinct_headers_keep_expected_higher_direction_result(tmp_path):
    source = tmp_path / 'paired.csv'
    source.write_text('unit,baseline,candidate,metadata\nu1,10,9,a\nu2,10,9,b\n')

    result = paired_csv(source, direction='higher', **paired_options())

    assert result['improvement'] == -1.0


def test_input_stream_is_consumed_but_not_closed_for_valid_csv(tmp_path):
    stream = io.StringIO('unit,baseline,candidate\nu1,10,9\nu2,10,9\n')

    result = paired_csv(tmp_path / 'retained.csv', input_stream=stream, **paired_options())

    assert result['improvement'] == 1.0
    assert stream.tell() == len(stream.getvalue())
    assert not stream.closed


def test_missing_requested_column_boundary_is_unchanged(tmp_path):
    source = tmp_path / 'paired.csv'
    source.write_text('unit,baseline\nu1,10\nu2,10\n')

    with pytest.raises(ValueError, match='missing requested pairing or score columns'):
        paired_csv(source, **paired_options())


@pytest.mark.parametrize(
    'columns',
    [
        {'candidate_column': 'baseline'},
        {'unit_column': 'candidate'},
        {'unit_column': 'baseline'},
        {'unit_column': 'baseline', 'candidate_column': 'baseline'},
    ],
)
def test_repeated_column_selection_fails_before_output(tmp_path, columns):
    source = tmp_path / 'paired.csv'
    output = tmp_path / 'metrics.json'
    sentinel = b'preserve this existing result'
    source.write_text('unit,baseline,candidate\n1,10,1\n2,20,2\n')
    output.write_bytes(sentinel)

    with pytest.raises(ValueError, match='distinct identity and score columns'):
        paired_csv(source, output=output, **paired_options(**columns))

    assert output.read_bytes() == sentinel


def test_nonfinite_score_boundary_is_unchanged(tmp_path):
    source = tmp_path / 'paired.csv'
    source.write_text('unit,baseline,candidate\nu1,10,nan\nu2,10,9\n')

    with pytest.raises(ValueError, match='Nonfinite observed scores'):
        paired_csv(source, **paired_options())


def test_api_enqueue_and_direct_worker_preserve_csv_failure_and_valid_provenance(tmp_path):
    """Exercise the actual API queue and paired worker branch in an isolated interpreter."""
    root = Path(__file__).resolve().parents[1]
    layouts = {}
    for scenario in ('duplicate', 'wide', 'narrow', 'unterminated', 'repeated', 'valid'):
        scenario_root = (tmp_path / scenario).resolve()
        layout = {
            'root': scenario_root,
            'database': (scenario_root / 'integration.sqlite').resolve(),
            'data': (scenario_root / 'data').resolve(),
            'tmp': (scenario_root / 'tmp').resolve(),
            'mpl': (scenario_root / 'mpl').resolve(),
        }
        scenario_root.mkdir(parents=True, exist_ok=True)
        layout['tmp'].mkdir(parents=True, exist_ok=True)
        layout['mpl'].mkdir(parents=True, exist_ok=True)
        layouts[scenario] = layout
    assert layouts['duplicate']['root'] != layouts['valid']['root']
    destinations = [
        path
        for layout in layouts.values()
        for key, path in layout.items()
        if key != 'root'
    ]
    assert len(destinations) == len(set(destinations))
    assert all(
        not (left in right.parents or right in left.parents)
        for index, left in enumerate(destinations)
        for right in destinations[index + 1:]
    )
    for scenario, layout in layouts.items():
        env = {
            **os.environ,
            'FOREST_DATA_DIR': str(layout['data']),
            'FOREST_DATABASE_URL': 'sqlite:///' + str(layout['database']),
            'FOREST_MODEL': '',
            'FOREST_OWNER_TOKEN': 'integration-test-owner',
            'TMPDIR': str(layout['tmp']),
            'MPLCONFIGDIR': str(layout['mpl']),
            'PYTHONPATH': str(root),
        }
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), 'api-worker-check', scenario],
            cwd=root, env=env, capture_output=True, text=True, timeout=45,
        )
        assert result.returncode == 0, result.stdout + result.stderr


def _run_api_worker_scenario(scenario):
    """Run from a child interpreter after its isolated settings are configured."""
    from fastapi.testclient import TestClient
    from sqlalchemy import select

    from services.api.common import project_dir
    from services.api.db import Analysis, Session, TaskRun, migrate
    from services.api.main import app
    from services.worker.execute import execute

    migrate()
    client = TestClient(app, headers={'Authorization': 'Bearer integration-test-owner'})

    def create_project(name):
        response = client.post('/api/projects', json={
            'name': name,
            'goal': 'Reject ambiguous paired CSV headers before analysis publication.',
            'mode': 'manual',
            'budget': {'allow_paid': False, 'max_runs': 10},
            'config': {
                'publication_profile': {'id': 'operational'},
                'verification_policy': 'optional',
            },
        })
        assert response.status_code == 200, response.text
        return response.json()

    def upload(project, content):
        response = client.post(
            f"/api/projects/{project['id']}/upload",
            params={'directory': 'uploads'},
            files={'file': ('paired.csv', content, 'text/csv')},
        )
        assert response.status_code == 200, response.text
        return response.json()

    def enqueue(project, path, request_id):
        response = client.post(
            f"/api/projects/{project['id']}/statistics/paired",
            json={
                'path': path,
                'unit_column': 'unit',
                'baseline_column': 'baseline',
                'candidate_column': 'candidate',
                'direction': 'lower',
                'bootstrap_samples': 100,
                'seed': 7,
                'request_id': request_id,
            },
        )
        assert response.status_code == 200, response.text
        run = response.json()
        assert run['status'] == 'queued'
        return run

    invalid = {
        'duplicate': (
            b'unit,baseline,candidate,candidate\nu1,10,9,100\nu2,10,9,100\n',
            'Duplicate CSV column names',
        ),
        'wide': (
            b'unit,baseline,candidate\nu1,10,9,100\nu2,10,9,100\n',
            'CSV row 2 width differs from its header',
        ),
        'narrow': (
            b'unit,baseline,candidate,metadata\nu1,10,9\nu2,10,9,b\n',
            'CSV row 2 width differs from its header',
        ),
        'unterminated': (
            b'unit,baseline,candidate\na,0,1\nb,0,"100\n',
            'Malformed paired CSV',
        ),
    }
    if scenario in invalid:
        project = create_project(f'Invalid paired CSV: {scenario}')
        content, expected_error = invalid[scenario]
        upload_result = upload(project, content)
        run = enqueue(project, upload_result['path'], f'{scenario}-run')
        output = project_dir(project['id']) / run['output_path']
        with Session() as session:
            assert session.scalar(select(Analysis).where(Analysis.project_id == project['id'])) is None

        with pytest.raises(ValueError, match=expected_error):
            execute(run['id'])

        assert (output / 'paired-input.csv').read_bytes() == content
        assert not (output / 'metrics.json').exists()
        with Session() as session:
            assert session.scalar(select(Analysis).where(Analysis.project_id == project['id'])) is None
    elif scenario == 'repeated':
        project = create_project('Repeated paired columns')
        path = upload(project, b'unit,baseline,candidate\nu1,10,1\nu2,20,2\n')['path']
        columns = {'unit_column': 'unit', 'baseline_column': 'baseline', 'candidate_column': 'candidate'}
        for repeated in (
            {'candidate_column': 'baseline'}, {'unit_column': 'baseline'}, {'unit_column': 'candidate'},
        ):
            response = client.post(
                f"/api/projects/{project['id']}/statistics/paired",
                json={'path': path, **columns, **repeated},
            )
            assert response.status_code == 422, response.text
            assert response.json()['detail']['code'] == 'DUPLICATE_COLUMN'
        with Session() as session:
            assert session.scalar(select(TaskRun).where(TaskRun.project_id == project['id'])) is None
    elif scenario == 'valid':
        project = create_project('Distinct paired headers')
        content = b'unit,baseline,candidate,metadata\nu1,10,9,a\nu2,10,9,b\n'
        upload_result = upload(project, content)
        run = enqueue(project, upload_result['path'], 'valid-run')
        output = project_dir(project['id']) / run['output_path']
        with Session() as session:
            assert not list(session.scalars(select(Analysis).where(Analysis.project_id == project['id'])))

        result = execute(run['id'])

        assert result['candidate_mean'] == 9.0
        assert result['improvement'] == 1.0
        assert (output / 'paired-input.csv').read_bytes() == content
        metrics = json.loads((output / 'metrics.json').read_text())
        assert metrics['candidate_mean'] == 9.0
        assert metrics['improvement'] == 1.0
        with Session() as session:
            analyses = list(session.scalars(select(Analysis).where(Analysis.project_id == project['id'])))
        assert len(analyses) == 1
        analysis = analyses[0]
        assert analysis.data['analysis_run_id'] == run['id']
        assert analysis.data['input_provenance']['input_record_id'] == run['id'] + ':paired-input'
        assert analysis.data['input_provenance']['artifact_path'].endswith('/paired-input.csv')
    else:
        raise AssertionError(f'Unknown API worker scenario: {scenario}')
    client.close()


if __name__ == '__main__' and len(sys.argv) == 3 and sys.argv[1] == 'api-worker-check':
    _run_api_worker_scenario(sys.argv[2])
